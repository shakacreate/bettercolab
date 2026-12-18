//! One in-memory Ed25519 identity and one pinned SSH host key per assignment.
//! The initial key is trusted only over WebPKI-validated, assignment-specific
//! Google WSS. No generic TCP proxy endpoint, PTY, or local process is used.
use super::gateway::{Assignment, Gateway, Socket};
use anyhow::{anyhow, bail, ensure, Result};
use futures_util::{SinkExt, StreamExt};
use russh::{
    client,
    keys::{Algorithm, PrivateKey, PrivateKeyWithHashAlg, PublicKey, PublicKeyOrCertificate},
    ChannelMsg, Preferred,
};
use russh_sftp::client::SftpSession;
use std::{
    borrow::Cow,
    collections::HashMap,
    path::Path,
    sync::{Arc, OnceLock},
    time::Duration,
};
use tokio::{
    io::{self, AsyncReadExt, AsyncWriteExt, DuplexStream},
    net::{TcpListener, TcpStream},
    sync::{Mutex, Semaphore},
    task::JoinHandle,
    time::timeout,
};
use tokio_tungstenite::tungstenite::Message;
use tokio_util::sync::CancellationToken;

type Client = client::Handle<HostCheck>;
struct HostCheck(Arc<OnceLock<PublicKey>>);
impl client::Handler for HostCheck {
    type Error = russh::Error;
    async fn check_server_key(
        &mut self,
        identity: &PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        let PublicKeyOrCertificate::PublicKey { key, .. } = identity else {
            return Ok(false);
        };
        if key.algorithm() != Algorithm::Ed25519 {
            return Ok(false);
        }
        let trusted = self.0.get_or_init(|| key.clone());
        Ok(trusted.key_data() == key.key_data())
    }
}
async fn handshake(
    stream: DuplexStream,
    key: Arc<PrivateKey>,
    pinned: Arc<OnceLock<PublicKey>>,
) -> Result<Arc<Client>> {
    let config = client::Config {
        preferred: Preferred {
            kex: Cow::Owned(vec![
                russh::kex::CURVE25519,
                russh::kex::CURVE25519_PRE_RFC_8731,
                russh::kex::EXTENSION_SUPPORT_AS_CLIENT,
                russh::kex::EXTENSION_OPENSSH_STRICT_KEX_AS_CLIENT,
            ]),
            key: Cow::Owned(vec![Algorithm::Ed25519]),
            cipher: Cow::Owned(vec![russh::cipher::AES_256_CTR]),
            mac: Cow::Owned(vec![
                russh::mac::HMAC_SHA256_ETM,
                russh::mac::HMAC_SHA512_ETM,
            ]),
            ..Preferred::default()
        },
        keepalive_interval: Some(Duration::from_secs(20)),
        keepalive_max: 3,
        ..client::Config::default()
    };
    let mut client = client::connect_stream(Arc::new(config), stream, HostCheck(pinned)).await?;
    let auth = client
        .authenticate_publickey("root", PrivateKeyWithHashAlg::new(key, None))
        .await?;
    ensure!(auth.success(), "SSH authentication refused");
    Ok(Arc::new(client))
}
async fn pump(ws: Socket, stream: DuplexStream) -> Result<()> {
    let (mut outgoing, mut incoming) = ws.split();
    let (mut read, mut write) = io::split(stream);
    let from_vm = async {
        while let Some(message) = incoming.next().await {
            match message? {
                Message::Binary(data) => write.write_all(&data).await?,
                Message::Close(_) => break,
                Message::Text(_) => bail!("Unexpected SSH framing"),
                _ => {}
            }
        }
        Ok::<_, anyhow::Error>(())
    };
    let to_vm = async {
        let mut data = vec![0; 65536];
        loop {
            let n = read.read(&mut data).await?;
            if n == 0 {
                break;
            }
            outgoing
                .send(Message::Binary(data[..n].to_vec().into()))
                .await?;
        }
        Ok::<_, anyhow::Error>(())
    };
    tokio::select! {a=from_vm=>a,b=to_vm=>b}
}
async fn run(ssh: &Client, command: &str) -> Result<String> {
    ensure!(
        !command.is_empty() && !command.contains('\0') && command.len() <= 1024 * 1024,
        "Invalid remote command"
    );
    let mut channel = ssh.channel_open_session().await?;
    channel.exec(true, command.as_bytes()).await?;
    channel.eof().await?;
    let mut output = Vec::new();
    let mut code = None;
    while let Some(event) = channel.wait().await {
        match event {
            ChannelMsg::Data { data } => {
                ensure!(
                    output.len() + data.len() <= 16 * 1024 * 1024,
                    "Remote output exceeded limit"
                );
                output.extend_from_slice(&data);
            }
            ChannelMsg::ExitStatus { exit_status } => code = Some(exit_status),
            ChannelMsg::Failure | ChannelMsg::ExitSignal { .. } => {
                bail!("Remote command rejected or terminated")
            }
            ChannelMsg::Close => break,
            _ => {} // Discard stderr: remote exceptions can include tokens.
        }
    }
    ensure!(
        code == Some(0),
        "Remote command failed or did not return status"
    );
    String::from_utf8(output).map_err(|_| anyhow!("Invalid remote stdout encoding"))
}
async fn bridge(ssh: Arc<Client>, mut socket: TcpStream, remote_port: u16) -> Result<()> {
    let peer = socket.peer_addr()?;
    ensure!(
        peer.ip().is_loopback() && remote_port >= 1024,
        "Invalid forwarding destination"
    );
    let channel = timeout(
        Duration::from_secs(20),
        ssh.channel_open_direct_tcpip(
            "127.0.0.1",
            remote_port.into(),
            "127.0.0.1",
            peer.port().into(),
        ),
    )
    .await??;
    let mut stream = channel.into_stream();
    io::copy_bidirectional(&mut socket, &mut stream).await?;
    Ok(())
}

struct Tunnel {
    port: u16,
    task: JoinHandle<()>,
}
impl Drop for Tunnel {
    fn drop(&mut self) {
        self.task.abort()
    }
}
pub(super) struct Ssh {
    key: Arc<PrivateKey>,
    pinned: Arc<OnceLock<PublicKey>>,
    session: Mutex<Option<Arc<Client>>>,
    stop: CancellationToken,
    forwards: Mutex<HashMap<u16, Tunnel>>,
}
impl Drop for Ssh {
    fn drop(&mut self) {
        self.stop.cancel()
    }
}
impl Ssh {
    pub fn new() -> Result<Self> {
        let key = PrivateKey::random(&mut rand10::rng(), Algorithm::Ed25519)?;
        Ok(Self {
            key: Arc::new(key),
            pinned: Arc::new(OnceLock::new()),
            session: Mutex::new(None),
            stop: CancellationToken::new(),
            forwards: Mutex::new(HashMap::new()),
        })
    }
    pub fn stop(&self) {
        self.stop.cancel();
    }
    async fn session(&self, gw: &Gateway, vm: &Assignment) -> Result<Arc<Client>> {
        let mut lock = self.session.lock().await;
        ensure!(!self.stop.is_cancelled(), "Assignment is closing");
        if let Some(client) = lock.as_ref().filter(|s| !s.is_closed()) {
            return Ok(client.clone());
        }
        self.forwards.lock().await.clear();
        let key = self.key.public_key().to_openssh()?;
        let ws = gw.ssh_channel(vm, key.trim()).await?;
        let (pipe, wire) = io::duplex(256 * 1024);
        let cancel = self.stop.child_token();
        tokio::spawn(async move {
            tokio::select! {_=cancel.cancelled()=>{},_=pump(ws,wire)=>{}}
        });
        let ssh = timeout(
            Duration::from_secs(20),
            handshake(pipe, self.key.clone(), self.pinned.clone()),
        )
        .await?
        .map_err(|_| anyhow!("SSH handshake, host-key validation, or authentication failed"))?;
        *lock = Some(ssh.clone());
        Ok(ssh)
    }
    pub async fn authenticate(&self, gw: &Gateway, vm: &Assignment) -> Result<()> {
        self.session(gw, vm).await?;
        Ok(())
    }
    pub async fn exec(&self, gw: &Gateway, vm: &Assignment, command: &str) -> Result<String> {
        let ssh = self.session(gw, vm).await?;
        tokio::select! {
            _=self.stop.cancelled()=>bail!("Assignment closed"),
            output=timeout(Duration::from_secs(12*3600),run(&ssh,command))=>output?
        }
    }
    pub async fn get(
        &self,
        gw: &Gateway,
        vm: &Assignment,
        remote: &str,
        local: &Path,
    ) -> Result<u64> {
        ensure!(
            remote.starts_with("/content/")
                && !remote.contains(['\0', '\n', '\r'])
                && !remote.split('/').any(|s| s == ".." || s == "."),
            "Untrusted remote path"
        );
        let ssh = self.session(gw, vm).await?;
        let transfer = async {
            let channel = ssh.channel_open_session().await?;
            channel.request_subsystem(true, "sftp").await?;
            let sftp = SftpSession::new(channel.into_stream()).await?;
            let meta = sftp.symlink_metadata(remote).await?;
            let expected = meta.len();
            ensure!(
                meta.file_type().is_file() && expected > 0,
                "Not a nonempty remote regular file"
            );
            let canonical = sftp.canonicalize(remote).await?;
            ensure!(canonical == remote, "Unexpected remote symlink");
            let handle = sftp.open(remote).await?;
            let actual = handle.metadata().await?;
            ensure!(
                actual.len() == expected && actual.file_type().is_file(),
                "Remote file changed"
            );
            let mut src = handle.take(expected.saturating_add(1));
            let mut dst = tokio::fs::OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(local)
                .await?;
            let copied = io::copy(&mut src, &mut dst).await?;
            dst.flush().await?;
            ensure!(copied == expected, "SFTP transfer incomplete");
            dst.sync_all().await?;
            drop(src);
            let _ = sftp.close().await;
            Ok::<_, anyhow::Error>(copied)
        };
        tokio::select! {
            _=self.stop.cancelled()=>bail!("Assignment closed"),
            result=timeout(Duration::from_secs(3600),transfer)=>result?
        }
    }
    pub async fn forward(&self, gw: &Gateway, vm: &Assignment, port: u16) -> Result<u16> {
        ensure!(port >= 1024, "Invalid remote port");
        let client = self.session(gw, vm).await?;
        let mut tunnels = self.forwards.lock().await;
        if let Some(t) = tunnels.get(&port).filter(|t| !t.task.is_finished()) {
            return Ok(t.port);
        }
        ensure!(
            tunnels.len() < 32 || tunnels.contains_key(&port),
            "Too many local SSH forwards"
        );
        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let local = listener.local_addr()?.port();
        let stop = self.stop.child_token();
        let task = tokio::spawn(async move {
            let limit = Arc::new(Semaphore::new(24));
            loop {
                let socket = tokio::select! {
                    _=stop.cancelled()=>break,
                    r=listener.accept()=>match r {Ok((s,_))=>s, Err(_)=>break}
                };
                if client.is_closed() {
                    break;
                }
                let Ok(permit) = limit.clone().try_acquire_owned() else {
                    continue;
                };
                let ssh = client.clone();
                let end = stop.child_token();
                tokio::spawn(async move {
                    let _permit = permit;
                    tokio::select! {_=end.cancelled()=>{},_=bridge(ssh,socket,port)=>{}}
                });
            }
        });
        tunnels.insert(port, Tunnel { port: local, task });
        Ok(local)
    }
}

#[cfg(test)]
#[path = "ssh_loopback.rs"]
mod ssh_loopback;

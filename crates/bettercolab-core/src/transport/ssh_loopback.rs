//! Exercise the production handshake, host-key check, exec reader and local
//! forwarding over a real encrypted SSH session. The test peer has no shell,
//! filesystem access or external address. Only its fixed echo channel exists.
use std::{
    borrow::Cow,
    sync::{Arc, OnceLock},
    time::Duration,
};

use anyhow::Result;
use russh::{
    cipher, compression, kex,
    keys::{Algorithm, PrivateKey, PublicKey},
    mac, server, Channel, ChannelId, Preferred,
};
use tokio::{
    io::{duplex, AsyncReadExt, AsyncWriteExt, DuplexStream},
    net::{TcpListener, TcpStream},
    time::timeout,
};

struct Peer(PublicKey);

impl server::Handler for Peer {
    type Error = russh::Error;

    async fn auth_publickey(
        &mut self,
        user: &str,
        key: server::VerifiedPublicKey<'_>,
    ) -> Result<server::Auth, Self::Error> {
        Ok(
            if user == "root" && key.public_key == &self.0 && key.algorithm == &Algorithm::Ed25519 {
                server::Auth::Accept
            } else {
                server::Auth::reject()
            },
        )
    }

    async fn channel_open_session(
        &mut self,
        _: Channel<server::Msg>,
        reply: server::ChannelOpenHandle,
        _: &mut server::Session,
    ) -> Result<(), Self::Error> {
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        id: ChannelId,
        command: &[u8],
        session: &mut server::Session,
    ) -> Result<(), Self::Error> {
        session.channel_success(id)?;
        if command == b"test:metrics" {
            session.data(id, b"metric-".to_vec())?;
            session.data(id, b"response\n".to_vec())?;
            session.exit_status_request(id, 0)?;
        } else {
            session.exit_status_request(id, 2)?;
        }
        session.eof(id)?;
        session.close(id)?;
        Ok(())
    }

    async fn channel_open_direct_tcpip(
        &mut self,
        channel: Channel<server::Msg>,
        host: &str,
        port: u32,
        _: &str,
        _: u32,
        reply: server::ChannelOpenHandle,
        _: &mut server::Session,
    ) -> Result<(), Self::Error> {
        if host == "127.0.0.1" && port == 8188 {
            reply.accept().await;
            tokio::spawn(async move {
                let (mut read, mut write) = tokio::io::split(channel.into_stream());
                let _ = tokio::io::copy(&mut read, &mut write).await;
                let _ = write.shutdown().await;
            });
        }
        Ok(())
    }
}

fn key() -> PrivateKey {
    PrivateKey::random(&mut rand10::rng(), Algorithm::Ed25519).expect("ephemeral SSH test key")
}

fn peer(host: PrivateKey, allowed: PublicKey) -> DuplexStream {
    let server = Arc::new(server::Config {
        auth_rejection_time: Duration::ZERO,
        keys: vec![host],
        preferred: Preferred {
            cipher: Cow::Borrowed(&[cipher::AES_256_CTR]),
            mac: Cow::Borrowed(&[mac::HMAC_SHA256_ETM, mac::HMAC_SHA512_ETM]),
            key: Cow::Borrowed(&[Algorithm::Ed25519]),
            kex: Cow::Borrowed(&[kex::CURVE25519, kex::EXTENSION_OPENSSH_STRICT_KEX_AS_SERVER]),
            compression: Cow::Borrowed(&[compression::NONE]),
            ..Default::default()
        },
        ..Default::default()
    });
    let (local, remote) = duplex(128 * 1024);
    tokio::spawn(async move {
        if let Ok(session) = server::run_stream(server, remote, Peer(allowed)).await {
            let _ = session.await;
        }
    });
    local
}

#[tokio::test]
async fn production_ssh_exec_and_forward_on_ephemeral_peer() -> Result<()> {
    timeout(Duration::from_secs(10), async {
        let client = Arc::new(key());
        let host = key();
        let public = host.public_key().clone();
        let pinned = Arc::new(OnceLock::new());
        let stream = peer(host, client.public_key().clone());
        let connection = super::handshake(stream, client, pinned.clone()).await?;
        assert_eq!(pinned.get(), Some(&public));
        assert_eq!(
            super::run(&connection, "test:metrics").await?.trim(),
            "metric-response"
        );
        assert!(super::run(&connection, "test:rejected").await.is_err());

        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let mut browser = TcpStream::connect(listener.local_addr()?).await?;
        let (socket, _) = listener.accept().await?;
        let bridge = tokio::spawn(super::bridge(connection, socket, 8188));
        // Span several SSH packets and verify all bytes arrive unmodified.
        let bytes: Vec<u8> = (0..131_077).map(|i| (i % 251) as u8).collect();
        let (mut reader, mut writer) = browser.split();
        let mut received = vec![0; bytes.len()];
        tokio::try_join!(writer.write_all(&bytes), reader.read_exact(&mut received))?;
        assert_eq!(received, bytes);
        writer.shutdown().await?;
        bridge.await??;
        Ok::<_, anyhow::Error>(())
    })
    .await?
}

#[tokio::test]
async fn production_ssh_rejects_changed_host_and_unregistered_client() -> Result<()> {
    timeout(Duration::from_secs(10), async {
        let client = Arc::new(key());
        let host = key();
        let pinned = Arc::new(OnceLock::from(host.public_key().clone()));
        let different = peer(key(), client.public_key().clone());
        assert!(super::handshake(different, client.clone(), pinned.clone())
            .await
            .is_err());
        assert_eq!(pinned.get(), Some(host.public_key()));
        let unauthorized = peer(host, key().public_key().clone());
        assert!(super::handshake(unauthorized, client, pinned)
            .await
            .is_err());
    })
    .await?;
    Ok(())
}

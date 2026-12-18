//! Outbound Google requests only. REST/RFC6455 share the same proxy and TLS
//! policy; local inference, callback listeners and loopback control stay direct.
use anyhow::{anyhow, ensure, Result};
use reqwest::{Client, Proxy};
use std::{
    sync::{Arc, RwLock},
    time::Duration,
};
use url::Url;

pub(crate) fn validate_proxy(s: &str) -> Result<()> {
    if s.is_empty() {
        return Ok(());
    }
    let bad = || anyhow!("Invalid HTTP(S) proxy URL");
    let u = Url::parse(s).map_err(|_| bad())?;
    let (_, authority) = s.trim_end_matches('/').split_once("://").ok_or_else(bad)?;
    ensure!(
        s.len() <= 2048
            && !authority.is_empty()
            && !authority.contains(['@', '/', '?', '#', '\\'])
            && !s.chars().any(|c| c.is_control() || c.is_whitespace())
            && matches!(u.scheme(), "http" | "https")
            && u.host().is_some()
            && u.port() != Some(0)
            && u.username().is_empty()
            && u.password().is_none()
            && u.path() == "/"
            && u.query().is_none()
            && u.fragment().is_none(),
        "Expected proxy http(s)://host[:port] without credentials, path, query or fragment"
    );
    Ok(())
}
#[derive(Clone)]
pub(super) struct RemoteHttp {
    tls: Arc<rustls::ClientConfig>,
    value: Arc<RwLock<(Client, Option<String>)>>,
}
impl RemoteHttp {
    pub fn new(tls: Arc<rustls::ClientConfig>) -> Result<Self> {
        let value = Self::build(&tls, "")?;
        Ok(Self {
            tls,
            value: Arc::new(RwLock::new((value, None))),
        })
    }
    fn build(tls: &rustls::ClientConfig, proxy: &str) -> Result<Client> {
        validate_proxy(proxy)?;
        let mut b = Client::builder()
            .use_preconfigured_tls(tls.clone())
            .https_only(true)
            .http1_only()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(40))
            .connect_timeout(Duration::from_secs(15));
        if !proxy.is_empty() {
            let exclude = reqwest::NoProxy::from_string("localhost,127.0.0.0/8,::1");
            b = b.no_proxy().proxy(Proxy::all(proxy)?.no_proxy(exclude));
        }
        Ok(b.build()?)
    }
    pub fn configure(&self, proxy: &str) -> Result<()> {
        let new = Self::build(&self.tls, proxy)?;
        *self
            .value
            .write()
            .unwrap_or_else(std::sync::PoisonError::into_inner) =
            (new, (!proxy.is_empty()).then(|| proxy.to_owned()));
        Ok(())
    }
    pub fn proxy_url(&self) -> Option<String> {
        self.value
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .1
            .clone()
    }
    #[cfg(test)]
    pub fn replace(&self, client: Client) {
        self.value
            .write()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .0 = client;
    }
    pub fn client(&self) -> Client {
        self.value
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .0
            .clone()
    }
    pub fn get<U: reqwest::IntoUrl>(&self, url: U) -> reqwest::RequestBuilder {
        self.client().get(url)
    }
    pub fn post<U: reqwest::IntoUrl>(&self, url: U) -> reqwest::RequestBuilder {
        self.client().post(url)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn proxy_accepts_only_plain_authorities() {
        for good in [
            "",
            "http://127.0.0.1:7890",
            "https://proxy.example",
            "http://[::1]:10809/",
        ] {
            assert!(validate_proxy(good).is_ok())
        }
        for bad in [
            "localhost:3128",
            "http://user:p@host:80",
            "http://@host:80",
            "file:///etc/hosts",
            "http://p:0",
            "https://p/a",
            "https://p/?password=abc",
            "https://p/secret/../",
            "http://p/#",
            "http://p:99999",
        ] {
            assert!(validate_proxy(bad).is_err(), "{bad}")
        }
    }
}

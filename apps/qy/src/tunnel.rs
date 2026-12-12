//! `qy local connect`: expose a cloud Local on a loopback port.
//!
//! Each accepted TCP connection opens one WebSocket to the hosted server's
//! tunnel endpoint, authenticated by a ticket the owner issued from the web
//! workbench. Bytes are forwarded verbatim, so any database driver works.
use async_trait::async_trait;
use futures_util::{SinkExt, StreamExt};
use quarry_service::{Failure, Result};
use std::{
    net::SocketAddr,
    sync::Arc,
    time::{SystemTime, UNIX_EPOCH},
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::Mutex;
use tokio_tungstenite::tungstenite::{Message, client::IntoClientRequest, http::HeaderValue};

fn failure(status: u16, code: &str, message: &str) -> Failure {
    Failure {
        status,
        code: code.into(),
        message: message.into(),
    }
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

#[derive(Debug, Clone)]
pub struct TicketLease {
    pub ticket: String,
    pub expires_at: u64,
}

#[async_trait]
pub trait TicketProvider: Send + Sync {
    async fn issue(&self) -> Result<TicketLease>;
}

const RENEW_BEFORE_EXPIRY_SECS: u64 = 600;

struct TicketCache {
    provider: Arc<dyn TicketProvider>,
    lease: Mutex<Option<TicketLease>>,
}

impl TicketCache {
    fn new(provider: Arc<dyn TicketProvider>) -> Self {
        Self {
            provider,
            lease: Mutex::new(None),
        }
    }

    async fn current(&self, now: u64) -> Result<String> {
        let mut guard = self.lease.lock().await;
        if let Some(lease) = guard.as_ref()
            && lease.expires_at > now.saturating_add(RENEW_BEFORE_EXPIRY_SECS)
        {
            return Ok(lease.ticket.clone());
        }
        let fresh = self.provider.issue().await?;
        validate_ticket(&fresh.ticket)?;
        let ticket = fresh.ticket.clone();
        *guard = Some(fresh);
        Ok(ticket)
    }

    async fn refresh(&self, rejected: &str) -> Result<String> {
        let mut guard = self.lease.lock().await;
        // Another task may have already rotated the ticket.
        if let Some(lease) = guard.as_ref()
            && lease.ticket != rejected
            && lease.expires_at > now_secs().saturating_add(RENEW_BEFORE_EXPIRY_SECS)
        {
            return Ok(lease.ticket.clone());
        }
        let fresh = self.provider.issue().await?;
        validate_ticket(&fresh.ticket)?;
        let ticket = fresh.ticket.clone();
        *guard = Some(fresh);
        Ok(ticket)
    }
}

fn validate_ticket(ticket: &str) -> Result<()> {
    if !ticket.starts_with("qt_") || ticket.len() > 100 {
        return Err(Failure::invalid(
            "Tunnel ticket must start with qt_; copy it from the workbench",
        ));
    }
    Ok(())
}

/// Build the WebSocket endpoint from the hosted Quarry address the user sees.
pub fn tunnel_url(server: &str) -> Result<url::Url> {
    let mut url = url::Url::parse(server.trim())
        .map_err(|_| Failure::invalid("Server must be an http(s) URL"))?;
    let loopback = matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"));
    let scheme = match url.scheme() {
        "https" => "wss",
        "http" if loopback => "ws",
        "http" => {
            return Err(Failure::invalid(
                "Use https for a remote Quarry server; http is only allowed on localhost",
            ));
        }
        _ => return Err(Failure::invalid("Server must be an http(s) URL")),
    };
    if !url.username().is_empty() || url.password().is_some() {
        return Err(Failure::invalid("Server URL must not contain credentials"));
    }
    url.set_scheme(scheme)
        .map_err(|_| Failure::invalid("Invalid server URL"))?;
    // Accept the workbench address (…/quarry/) as well as the bare origin.
    let base = url
        .path()
        .trim_end_matches('/')
        .trim_end_matches("/quarry")
        .to_owned();
    url.set_path(&format!("{base}/api/db/local/tunnel"));
    url.set_query(None);
    url.set_fragment(None);
    Ok(url)
}

async fn open(
    url: &url::Url,
    ticket: &str,
) -> Result<
    tokio_tungstenite::WebSocketStream<tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>>,
> {
    let mut request = url
        .as_str()
        .into_client_request()
        .map_err(|_| Failure::invalid("Invalid tunnel URL"))?;
    request.headers_mut().insert(
        "Authorization",
        HeaderValue::from_str(&format!("Bearer {ticket}"))
            .map_err(|_| Failure::invalid("Invalid tunnel ticket"))?,
    );
    let (socket, _) = tokio::time::timeout(
        std::time::Duration::from_secs(15),
        tokio_tungstenite::connect_async(request),
    )
    .await
    .map_err(|_| failure(503, "unavailable", "Quarry server did not answer"))?
    .map_err(|error| match error {
        tokio_tungstenite::tungstenite::Error::Http(response) => {
            let status = response.status().as_u16();
            let message = match status {
                401 => "Tunnel ticket expired or revoked; copy a new one from the workbench",
                403 => "Not allowed to open this cloud Local",
                404 => "Cloud Local is not enabled on this server",
                429 => "Too many open tunnel connections",
                503 => "Cloud Local is not running; start it from the workbench",
                _ => "Quarry server refused the tunnel",
            };
            failure(status, "tunnel", message)
        }
        _ => failure(503, "unavailable", "Cannot reach the Quarry server"),
    })?;
    Ok(socket)
}

async fn bridge_socket(
    socket: tokio_tungstenite::WebSocketStream<
        tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>,
    >,
    mut tcp: tokio::net::TcpStream,
) -> Result<()> {
    let _ = tcp.set_nodelay(true);
    let (mut reader, mut writer) = tcp.split();
    let (mut sink, mut stream) = socket.split();
    let upstream = async {
        let mut buffer = vec![0u8; 64 * 1024];
        loop {
            match reader.read(&mut buffer).await {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if sink
                        .send(Message::Binary(buffer[..n].to_vec().into()))
                        .await
                        .is_err()
                    {
                        break;
                    }
                }
            }
        }
        let _ = sink.send(Message::Close(None)).await;
    };
    let downstream = async {
        while let Some(Ok(message)) = stream.next().await {
            match message {
                Message::Binary(bytes) => {
                    if writer.write_all(&bytes).await.is_err() {
                        break;
                    }
                }
                Message::Close(_) => break,
                _ => {}
            }
        }
        let _ = writer.shutdown().await;
    };
    tokio::select! {
        _ = upstream => {},
        _ = downstream => {},
    }
    Ok(())
}

async fn bridge(url: url::Url, ticket: String, tcp: tokio::net::TcpStream) -> Result<()> {
    let socket = open(&url, &ticket).await?;
    bridge_socket(socket, tcp).await
}

async fn bridge_with_cache(
    url: url::Url,
    cache: Arc<TicketCache>,
    tcp: tokio::net::TcpStream,
) -> Result<()> {
    let ticket = cache.current(now_secs()).await?;
    let socket = match open(&url, &ticket).await {
        Ok(ws) => ws,
        Err(error) if error.status == 401 => {
            let fresh = cache.refresh(&ticket).await?;
            open(&url, &fresh).await?
        }
        Err(error) => return Err(error),
    };
    bridge_socket(socket, tcp).await
}

pub async fn connect(server: &str, ticket: &str, port: u16) -> Result<()> {
    let _ = rustls::crypto::ring::default_provider().install_default();
    validate_ticket(ticket)?;
    let url = tunnel_url(server)?;
    // Fail fast on a bad ticket or stopped database before listening.
    open(&url, ticket).await?.close(None).await.ok();
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let listener = tokio::net::TcpListener::bind(address).await.map_err(|_| {
        Failure::invalid(format!(
            "Port {port} is already in use; pick another with --port"
        ))
    })?;
    eprintln!(
        "Cloud Local tunnel ready on 127.0.0.1:{} (Ctrl-C to stop)",
        listener.local_addr()?.port()
    );
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let (tcp, _) = match accepted {
                    Ok(pair) => pair,
                    Err(error) => {
                        eprintln!("Tunnel accept error (continuing): {error}");
                        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                        continue;
                    }
                };
                let url = url.clone();
                let ticket = ticket.to_owned();
                tokio::spawn(async move {
                    if let Err(error) = bridge(url, ticket, tcp).await {
                        eprintln!("Tunnel connection failed: {}", error.message);
                    }
                });
            }
            _ = tokio::signal::ctrl_c() => {
                eprintln!("Tunnel stopped");
                return Ok(());
            }
        }
    }
}

/// Expose a YLab-managed Local on `127.0.0.1:<port>` with automatic ticket
/// renewal when a ticket approaches expiry or is rejected with HTTP 401.
pub async fn serve_with_provider(
    server: &str,
    provider: Arc<dyn TicketProvider>,
    port: u16,
    on_ready: Option<Box<dyn FnOnce(u16) -> Result<()> + Send>>,
) -> Result<()> {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let url = tunnel_url(server)?;
    let cache = Arc::new(TicketCache::new(provider));
    let initial = cache.current(now_secs()).await?;
    open(&url, &initial).await?.close(None).await.ok();
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let listener = tokio::net::TcpListener::bind(address).await.map_err(|_| {
        Failure::invalid(format!(
            "Port {port} is already in use; pick another with --port"
        ))
    })?;
    let bound_port = listener.local_addr()?.port();
    if let Some(callback) = on_ready {
        callback(bound_port)?;
    }
    eprintln!("YLab Local tunnel ready on 127.0.0.1:{bound_port} (Ctrl-C to stop)");
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let (tcp, _) = match accepted {
                    Ok(pair) => pair,
                    Err(error) => {
                        eprintln!("Tunnel accept error (continuing): {error}");
                        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                        continue;
                    }
                };
                let url = url.clone();
                let cache = cache.clone();
                tokio::spawn(async move {
                    if let Err(error) = bridge_with_cache(url, cache, tcp).await {
                        eprintln!("Tunnel connection failed: {}", error.message);
                    }
                });
            }
            _ = tokio::signal::ctrl_c() => {
                eprintln!("Tunnel stopped");
                return Ok(());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn tunnel_url_accepts_workbench_address_and_requires_tls_remotely() {
        assert_eq!(
            tunnel_url("https://q.example.com/quarry/")
                .unwrap()
                .as_str(),
            "wss://q.example.com/api/db/local/tunnel"
        );
        assert_eq!(
            tunnel_url("https://q.example.com/tools/").unwrap().as_str(),
            "wss://q.example.com/tools/api/db/local/tunnel"
        );
        assert_eq!(
            tunnel_url("http://127.0.0.1:8080").unwrap().as_str(),
            "ws://127.0.0.1:8080/api/db/local/tunnel"
        );
        assert!(tunnel_url("http://q.example.com").is_err());
        assert!(tunnel_url("https://u:p@q.example.com").is_err());
        assert!(tunnel_url("ftp://q.example.com").is_err());
    }

    #[tokio::test]
    async fn ticket_cache_renews_before_expiry_and_on_rejection() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        struct FakeProvider {
            calls: AtomicUsize,
        }
        #[async_trait]
        impl TicketProvider for FakeProvider {
            async fn issue(&self) -> Result<TicketLease> {
                let n = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
                Ok(TicketLease {
                    ticket: format!("qt_lease_{n}"),
                    expires_at: 2000 + (n as u64) * 3600,
                })
            }
        }

        let provider = Arc::new(FakeProvider {
            calls: AtomicUsize::new(0),
        });
        let cache = TicketCache::new(provider.clone());
        let first = cache.current(1000).await.unwrap();
        assert_eq!(first, "qt_lease_1");
        assert_eq!(cache.current(2000).await.unwrap(), "qt_lease_1");
        assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
        // Approaching expiry triggers renewal.
        let renewed = cache.current(5200).await.unwrap();
        assert_eq!(renewed, "qt_lease_2");
        assert_eq!(provider.calls.load(Ordering::SeqCst), 2);
        // Explicit 401 refresh rotates immediately.
        let rotated = cache.refresh("qt_lease_2").await.unwrap();
        assert_eq!(rotated, "qt_lease_3");
        assert_eq!(provider.calls.load(Ordering::SeqCst), 3);
    }
}

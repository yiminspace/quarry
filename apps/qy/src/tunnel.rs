//! `qy local connect` / `ylab db local tunnel`: expose a cloud Local on a
//! loopback port.
//!
//! Clients offer `Sec-WebSocket-Protocol: quarry-tunnel-yamux-v1` to multiplex
//! all local TCP connections over a single persistent WebSocket with automatic
//! reconnection and bidirectional Ping/Pong keepalive. When talking to an older
//! server that does not negotiate the subprotocol, the client falls back
//! transparently to one WebSocket per TCP connection (also with Ping/Pong
//! keepalive).
use async_trait::async_trait;
use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use quarry_platform::{TUNNEL_MUX_PROTOCOL, TunnelKeepalive, yamux_config};
use quarry_service::{Failure, Result};
use std::{
    future::{Future, poll_fn},
    net::SocketAddr,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    task::Poll,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::sync::{Mutex, OwnedSemaphorePermit, Semaphore, mpsc, oneshot, watch};
use tokio_tungstenite::tungstenite::{
    Error as WsError, Message,
    client::IntoClientRequest,
    error::{ProtocolError, SubProtocolError},
    http::HeaderValue,
};
use tokio_util::{
    compat::{FuturesAsyncReadCompatExt, TokioAsyncReadCompatExt},
    sync::CancellationToken,
};

type ClientWs =
    tokio_tungstenite::WebSocketStream<tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>>;

const CLIENT_MUX_MAX_STREAMS: usize = 512;
const DUPLEX_BUFFER_BYTES: usize = 256 * 1024;
const OPEN_STREAM_TIMEOUT: Duration = Duration::from_secs(10);
const RECONNECT_BACKOFF_INITIAL: Duration = Duration::from_millis(200);
const RECONNECT_BACKOFF_MAX: Duration = Duration::from_secs(5);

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

#[derive(Clone)]
enum TicketSource {
    Static(String),
    Cached(Arc<TicketCache>),
}

impl TicketSource {
    async fn current(&self) -> Result<String> {
        match self {
            Self::Static(ticket) => Ok(ticket.clone()),
            Self::Cached(cache) => cache.current(now_secs()).await,
        }
    }

    async fn refresh(&self, rejected: &str) -> Result<Option<String>> {
        match self {
            Self::Static(_) => Ok(None),
            Self::Cached(cache) => cache.refresh(rejected).await.map(Some),
        }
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

struct OpenedSocket {
    socket: ClientWs,
    mux: bool,
}

async fn open_once(
    url: &url::Url,
    ticket: &str,
    offer_mux: bool,
) -> std::result::Result<OpenedSocket, OpenError> {
    let mut request = url
        .as_str()
        .into_client_request()
        .map_err(|_| OpenError::Fatal(Failure::invalid("Invalid tunnel URL")))?;
    request.headers_mut().insert(
        "Authorization",
        HeaderValue::from_str(&format!("Bearer {ticket}"))
            .map_err(|_| OpenError::Fatal(Failure::invalid("Invalid tunnel ticket")))?,
    );
    if offer_mux {
        request.headers_mut().insert(
            "Sec-WebSocket-Protocol",
            HeaderValue::from_static(TUNNEL_MUX_PROTOCOL),
        );
    }
    let (socket, response) = tokio::time::timeout(
        Duration::from_secs(15),
        tokio_tungstenite::connect_async(request),
    )
    .await
    .map_err(|_| OpenError::Fatal(failure(503, "unavailable", "Quarry server did not answer")))?
    .map_err(|error| match error {
        WsError::Protocol(ProtocolError::SecWebSocketSubProtocolError(
            SubProtocolError::NoSubProtocol,
        )) if offer_mux => OpenError::LegacyServer,
        WsError::Http(response) => {
            let status = response.status().as_u16();
            let message = match status {
                401 => "Tunnel ticket expired or revoked; copy a new one from the workbench",
                403 => "Not allowed to open this cloud Local",
                404 => "Cloud Local is not enabled on this server",
                429 => "Too many open tunnel connections",
                503 => "Cloud Local is not running; start it from the workbench",
                _ => "Quarry server refused the tunnel",
            };
            OpenError::Fatal(failure(status, "tunnel", message))
        }
        _ => OpenError::Fatal(failure(
            503,
            "unavailable",
            "Cannot reach the Quarry server",
        )),
    })?;
    let mux = offer_mux
        && response
            .headers()
            .get("sec-websocket-protocol")
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| v.trim() == TUNNEL_MUX_PROTOCOL);
    Ok(OpenedSocket { socket, mux })
}

enum OpenError {
    LegacyServer,
    Fatal(Failure),
}

async fn open_negotiated(url: &url::Url, ticket: &str, offer_mux: bool) -> Result<OpenedSocket> {
    match open_once(url, ticket, offer_mux).await {
        Ok(opened) => Ok(opened),
        Err(OpenError::LegacyServer) => match open_once(url, ticket, false).await {
            Ok(opened) => Ok(opened),
            Err(OpenError::Fatal(err)) => Err(err),
            Err(OpenError::LegacyServer) => Err(failure(
                503,
                "unavailable",
                "Cannot reach the Quarry server",
            )),
        },
        Err(OpenError::Fatal(err)) => Err(err),
    }
}

async fn open_with_source(
    url: &url::Url,
    tickets: &TicketSource,
    offer_mux: bool,
) -> Result<OpenedSocket> {
    let ticket = tickets.current().await?;
    match open_negotiated(url, &ticket, offer_mux).await {
        Ok(opened) => Ok(opened),
        Err(error) if error.status == 401 => {
            if let Some(fresh) = tickets.refresh(&ticket).await? {
                open_negotiated(url, &fresh, offer_mux).await
            } else {
                Err(error)
            }
        }
        Err(error) => Err(error),
    }
}

/// Bidirectional WebSocket ↔ byte stream bridge with periodic WS `Ping`,
/// immediate `Pong` flushing, write timeouts, and dead-peer timeout eviction.
async fn pump_ws_io<IO>(socket: ClientWs, io: IO, keepalive: TunnelKeepalive)
where
    IO: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut ws_sink, mut ws_stream) = socket.split();
    let (mut io_reader, mut io_writer) = tokio::io::split(io);
    let started = Instant::now();
    let last_rx_ms = Arc::new(AtomicU64::new(0));
    let (ctrl_tx, mut ctrl_rx) = mpsc::channel::<()>(8);

    let reader_last_rx = last_rx_ms.clone();
    let downstream = async move {
        while let Some(Ok(message)) = ws_stream.next().await {
            match message {
                Message::Binary(bytes) => {
                    reader_last_rx.store(started.elapsed().as_millis() as u64, Ordering::Relaxed);
                    if io_writer.write_all(&bytes).await.is_err() {
                        break;
                    }
                }
                Message::Ping(_) => {
                    reader_last_rx.store(started.elapsed().as_millis() as u64, Ordering::Relaxed);
                    let _ = ctrl_tx.try_send(());
                }
                Message::Pong(_) | Message::Text(_) => {
                    reader_last_rx.store(started.elapsed().as_millis() as u64, Ordering::Relaxed);
                }
                Message::Close(_) => break,
                Message::Frame(_) => {}
            }
        }
        let _ = io_writer.shutdown().await;
    };

    let upstream = async move {
        let mut buffer = vec![0u8; 64 * 1024];
        let mut ping = tokio::time::interval(keepalive.ping_interval);
        ping.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        ping.tick().await;
        let pong_timeout_ms = keepalive.pong_timeout.as_millis() as u64;

        loop {
            tokio::select! {
                _ = ping.tick() => {
                    let idle_ms = (started.elapsed().as_millis() as u64)
                        .saturating_sub(last_rx_ms.load(Ordering::Relaxed));
                    if idle_ms >= pong_timeout_ms {
                        break;
                    }
                    if !matches!(
                        tokio::time::timeout(
                            keepalive.write_timeout,
                            ws_sink.send(Message::Ping(Bytes::new())),
                        )
                        .await,
                        Ok(Ok(()))
                    ) {
                        break;
                    }
                }
                ctrl = ctrl_rx.recv() => {
                    if ctrl.is_none() {
                        break;
                    }
                    if !matches!(
                        tokio::time::timeout(keepalive.write_timeout, ws_sink.flush()).await,
                        Ok(Ok(()))
                    ) {
                        break;
                    }
                }
                read = io_reader.read(&mut buffer) => {
                    match read {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            let payload = Bytes::copy_from_slice(&buffer[..n]);
                            if !matches!(
                                tokio::time::timeout(
                                    keepalive.write_timeout,
                                    ws_sink.send(Message::Binary(payload)),
                                )
                                .await,
                                Ok(Ok(()))
                            ) {
                                break;
                            }
                        }
                    }
                }
            }
        }
        let _ =
            tokio::time::timeout(Duration::from_secs(2), ws_sink.send(Message::Close(None))).await;
    };

    tokio::select! {
        _ = upstream => {},
        _ = downstream => {},
    }
}

async fn bridge_socket(
    socket: ClientWs,
    tcp: tokio::net::TcpStream,
    keepalive: TunnelKeepalive,
    cancel: CancellationToken,
) -> Result<()> {
    let _ = tcp.set_nodelay(true);
    tokio::select! {
        _ = cancel.cancelled() => {},
        _ = pump_ws_io(socket, tcp, keepalive) => {},
    }
    Ok(())
}

async fn bridge_legacy(
    url: url::Url,
    tickets: TicketSource,
    tcp: tokio::net::TcpStream,
    keepalive: TunnelKeepalive,
    cancel: CancellationToken,
) -> Result<()> {
    let opened = tokio::select! {
        _ = cancel.cancelled() => return Ok(()),
        res = open_with_source(&url, &tickets, false) => res?,
    };
    bridge_socket(opened.socket, tcp, keepalive, cancel).await
}

struct MuxStreamGuard {
    stream: yamux::Stream,
    _permit: OwnedSemaphorePermit,
}

enum OpenStreamError {
    Capacity,
    Broken,
}

struct MuxSession {
    open_tx: mpsc::Sender<oneshot::Sender<std::result::Result<yamux::Stream, String>>>,
    stream_permits: Arc<Semaphore>,
    closed_rx: watch::Receiver<bool>,
    cancel: CancellationToken,
}

impl MuxSession {
    fn spawn(socket: ClientWs, keepalive: TunnelKeepalive, max_streams: usize) -> Arc<Self> {
        let max_streams = max_streams.max(2);
        let (io_mux, io_ws) = tokio::io::duplex(DUPLEX_BUFFER_BYTES);
        let mut conn = yamux::Connection::new(
            io_mux.compat(),
            yamux_config(max_streams),
            yamux::Mode::Client,
        );
        let (open_tx, mut open_rx) =
            mpsc::channel::<oneshot::Sender<std::result::Result<yamux::Stream, String>>>(128);
        // Keep active streams strictly below `max_streams` so a burst of local
        // connections applies backpressure instead of triggering yamux's fatal
        // `ConnectionError::TooManyStreams` across the whole WebSocket.
        let stream_permits = Arc::new(Semaphore::new(max_streams - 1));
        let (closed_tx, closed_rx) = watch::channel(false);
        let cancel = CancellationToken::new();
        let task_cancel = cancel.clone();

        tokio::spawn(async move {
            let ws_task = pump_ws_io(socket, io_ws, keepalive);
            let mux_task = async {
                let mut pending: Option<
                    oneshot::Sender<std::result::Result<yamux::Stream, String>>,
                > = None;
                let _ = poll_fn(|cx| {
                    loop {
                        // Drain inbound/control frames and ensure newly-pushed
                        // outbound stream receivers are polled so their wakers
                        // are registered with the task before returning Pending.
                        loop {
                            match conn.poll_next_inbound(cx) {
                                Poll::Ready(Some(Ok(_unexpected))) => {}
                                Poll::Ready(Some(Err(err))) => return Poll::Ready(Err(err)),
                                Poll::Ready(None) => return Poll::Ready(Ok(())),
                                Poll::Pending => break,
                            }
                        }
                        let mut opened_any = false;
                        loop {
                            if pending.is_none() {
                                match open_rx.poll_recv(cx) {
                                    Poll::Ready(Some(reply)) => pending = Some(reply),
                                    Poll::Ready(None) => return conn.poll_close(cx),
                                    Poll::Pending => break,
                                }
                            }
                            if let Some(reply) = pending.take() {
                                match conn.poll_new_outbound(cx) {
                                    Poll::Ready(Ok(stream)) => {
                                        let _ = reply.send(Ok(stream));
                                        opened_any = true;
                                    }
                                    Poll::Ready(Err(err)) => {
                                        let _ = reply.send(Err(err.to_string()));
                                        return Poll::Ready(Err(err));
                                    }
                                    Poll::Pending => {
                                        pending = Some(reply);
                                        break;
                                    }
                                }
                            }
                        }
                        if !opened_any {
                            return Poll::Pending;
                        }
                    }
                })
                .await;
            };

            tokio::select! {
                _ = task_cancel.cancelled() => {},
                _ = ws_task => {},
                _ = mux_task => {},
            }
            let _ = closed_tx.send(true);
        });

        Arc::new(Self {
            open_tx,
            stream_permits,
            closed_rx,
            cancel,
        })
    }

    fn is_closed(&self) -> bool {
        *self.closed_rx.borrow() || self.open_tx.is_closed()
    }

    async fn wait_closed(&self) {
        let mut rx = self.closed_rx.clone();
        while !*rx.borrow_and_update() {
            if rx.changed().await.is_err() {
                break;
            }
        }
    }

    async fn open_stream(&self) -> std::result::Result<MuxStreamGuard, OpenStreamError> {
        let permit = tokio::select! {
            _ = self.cancel.cancelled() => return Err(OpenStreamError::Broken),
            res = tokio::time::timeout(
                OPEN_STREAM_TIMEOUT,
                self.stream_permits.clone().acquire_owned(),
            ) => match res {
                Ok(Ok(permit)) => permit,
                Ok(Err(_)) => return Err(OpenStreamError::Broken),
                Err(_) => return Err(OpenStreamError::Capacity),
            },
        };
        if self.is_closed() {
            return Err(OpenStreamError::Broken);
        }
        let (tx, rx) = oneshot::channel();
        tokio::time::timeout(OPEN_STREAM_TIMEOUT, self.open_tx.send(tx))
            .await
            .map_err(|_| OpenStreamError::Broken)?
            .map_err(|_| OpenStreamError::Broken)?;
        let stream = tokio::time::timeout(OPEN_STREAM_TIMEOUT, rx)
            .await
            .map_err(|_| OpenStreamError::Broken)?
            .map_err(|_| OpenStreamError::Broken)?
            .map_err(|_| OpenStreamError::Broken)?;
        Ok(MuxStreamGuard {
            stream,
            _permit: permit,
        })
    }

    fn shutdown(&self) {
        self.cancel.cancel();
    }
}

enum ClientChannel {
    Mux(MuxStreamGuard),
    Legacy(Box<ClientWs>),
}

struct MuxManager {
    url: url::Url,
    tickets: TicketSource,
    keepalive: TunnelKeepalive,
    max_streams: usize,
    session: Mutex<Option<Arc<MuxSession>>>,
    connect_lock: Mutex<()>,
    cancel: CancellationToken,
}

impl MuxManager {
    fn new(
        url: url::Url,
        tickets: TicketSource,
        keepalive: TunnelKeepalive,
        max_streams: usize,
        initial_socket: ClientWs,
    ) -> Arc<Self> {
        let session = MuxSession::spawn(initial_socket, keepalive, max_streams);
        Arc::new(Self {
            url,
            tickets,
            keepalive,
            max_streams,
            session: Mutex::new(Some(session)),
            connect_lock: Mutex::new(()),
            cancel: CancellationToken::new(),
        })
    }

    fn spawn_supervisor(self: &Arc<Self>) {
        let manager = Arc::clone(self);
        tokio::spawn(async move {
            let mut backoff = RECONNECT_BACKOFF_INITIAL;
            loop {
                if manager.cancel.is_cancelled() {
                    break;
                }
                let current = { manager.session.lock().await.clone() };
                if let Some(session) = current {
                    tokio::select! {
                        _ = manager.cancel.cancelled() => break,
                        _ = session.wait_closed() => {}
                    }
                    backoff = RECONNECT_BACKOFF_INITIAL;
                }
                if manager.cancel.is_cancelled() {
                    break;
                }
                match manager.ensure_connected().await {
                    Ok(true) => {
                        backoff = RECONNECT_BACKOFF_INITIAL;
                    }
                    Ok(false) => {
                        // Server no longer offers mux; stop background reconnects and let
                        // per-TCP requests fall back on demand.
                        break;
                    }
                    Err(error) => {
                        if manager.cancel.is_cancelled() {
                            break;
                        }
                        eprintln!(
                            "Tunnel reconnecting in {}ms: {}",
                            backoff.as_millis(),
                            error.message
                        );
                        tokio::select! {
                            _ = manager.cancel.cancelled() => break,
                            _ = tokio::time::sleep(backoff) => {}
                        }
                        backoff = (backoff * 2).min(RECONNECT_BACKOFF_MAX);
                    }
                }
            }
        });
    }

    async fn open_cancellable(&self) -> Result<OpenedSocket> {
        tokio::select! {
            _ = self.cancel.cancelled() => Err(failure(503, "cancelled", "Tunnel stopped")),
            res = open_with_source(&self.url, &self.tickets, true) => res,
        }
    }

    async fn replace_session(&self, replacement: Option<Arc<MuxSession>>) {
        let previous = {
            let mut guard = self.session.lock().await;
            std::mem::replace(&mut *guard, replacement)
        };
        if let Some(old) = previous {
            old.shutdown();
        }
    }

    async fn ensure_connected(&self) -> Result<bool> {
        let _guard = self.connect_lock.lock().await;
        if self.cancel.is_cancelled() {
            return Err(failure(503, "cancelled", "Tunnel stopped"));
        }
        if let Some(existing) = self.session.lock().await.as_ref()
            && !existing.is_closed()
        {
            return Ok(true);
        }
        let opened = self.open_cancellable().await?;
        if self.cancel.is_cancelled() {
            let mut ws = opened.socket;
            let _ = ws.close(None).await;
            return Err(failure(503, "cancelled", "Tunnel stopped"));
        }
        if opened.mux {
            let fresh = MuxSession::spawn(opened.socket, self.keepalive, self.max_streams);
            self.replace_session(Some(fresh)).await;
            Ok(true)
        } else {
            let mut ws = opened.socket;
            let _ = ws.close(None).await;
            self.replace_session(None).await;
            Ok(false)
        }
    }

    async fn open_channel(&self) -> Result<ClientChannel> {
        let mut failed_session: Option<Arc<MuxSession>> = None;
        if let Some(existing) = self.session.lock().await.clone()
            && !existing.is_closed()
        {
            match existing.open_stream().await {
                Ok(guard) => return Ok(ClientChannel::Mux(guard)),
                Err(OpenStreamError::Capacity) => {
                    return Err(failure(429, "busy", "Too many open tunnel connections"));
                }
                Err(OpenStreamError::Broken) => {
                    failed_session = Some(existing);
                }
            }
        }

        // Session missing, closed, or timed out: serialize reconnection so
        // concurrent local connects share a single new WebSocket.
        let guard = self.connect_lock.lock().await;
        if self.cancel.is_cancelled() {
            return Err(failure(503, "cancelled", "Tunnel stopped"));
        }
        let candidate = {
            let current = self.session.lock().await.clone();
            current.filter(|existing| {
                !existing.is_closed()
                    && !failed_session
                        .as_ref()
                        .is_some_and(|failed| Arc::ptr_eq(failed, existing))
            })
        };
        if let Some(fresh_existing) = candidate {
            // Release connect_lock before awaiting stream creation on the
            // session another task just established.
            drop(guard);
            return match fresh_existing.open_stream().await {
                Ok(stream) => Ok(ClientChannel::Mux(stream)),
                Err(OpenStreamError::Capacity) => {
                    Err(failure(429, "busy", "Too many open tunnel connections"))
                }
                Err(OpenStreamError::Broken) => Err(failure(
                    503,
                    "unavailable",
                    "Tunnel stream could not be opened",
                )),
            };
        }

        let opened = self.open_cancellable().await?;
        if self.cancel.is_cancelled() {
            let mut ws = opened.socket;
            let _ = ws.close(None).await;
            return Err(failure(503, "cancelled", "Tunnel stopped"));
        }
        if !opened.mux {
            self.replace_session(None).await;
            return Ok(ClientChannel::Legacy(Box::new(opened.socket)));
        }
        let fresh = MuxSession::spawn(opened.socket, self.keepalive, self.max_streams);
        self.replace_session(Some(fresh.clone())).await;
        drop(guard);

        match fresh.open_stream().await {
            Ok(stream) => Ok(ClientChannel::Mux(stream)),
            Err(OpenStreamError::Capacity) => {
                Err(failure(429, "busy", "Too many open tunnel connections"))
            }
            Err(OpenStreamError::Broken) => Err(failure(
                503,
                "unavailable",
                "Tunnel stream could not be opened",
            )),
        }
    }

    async fn shutdown(&self) {
        self.cancel.cancel();
        // Wait for any in-flight reconnect to observe cancellation and exit
        // before draining the active session, preventing late session leaks.
        let _guard = self.connect_lock.lock().await;
        self.replace_session(None).await;
    }
}

async fn bridge_mux_tcp(
    manager: Arc<MuxManager>,
    mut tcp: tokio::net::TcpStream,
    cancel: CancellationToken,
) -> Result<()> {
    let _ = tcp.set_nodelay(true);
    let channel = tokio::select! {
        _ = cancel.cancelled() => return Ok(()),
        res = manager.open_channel() => res?,
    };
    match channel {
        ClientChannel::Mux(guard) => {
            let MuxStreamGuard { stream, _permit } = guard;
            let mut stream = stream.compat();
            tokio::select! {
                _ = cancel.cancelled() => {},
                _ = tokio::io::copy_bidirectional(&mut tcp, &mut stream) => {},
            }
            Ok(())
        }
        ClientChannel::Legacy(socket) => {
            bridge_socket(*socket, tcp, manager.keepalive, cancel).await
        }
    }
}

async fn run_tunnel_listener<F>(
    url: url::Url,
    tickets: TicketSource,
    port: u16,
    keepalive: TunnelKeepalive,
    banner_prefix: &str,
    on_ready: Option<Box<dyn FnOnce(u16) -> Result<()> + Send>>,
    shutdown: F,
) -> Result<()>
where
    F: Future<Output = ()>,
{
    let initial = open_with_source(&url, &tickets, true).await?;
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

    let listener_cancel = CancellationToken::new();
    let mux_manager = if initial.mux {
        let manager = MuxManager::new(
            url.clone(),
            tickets.clone(),
            keepalive,
            CLIENT_MUX_MAX_STREAMS,
            initial.socket,
        );
        manager.spawn_supervisor();
        Some(manager)
    } else {
        let mut ws = initial.socket;
        let _ = ws.close(None).await;
        None
    };

    let mode_label = if mux_manager.is_some() {
        "multiplexed"
    } else {
        "legacy"
    };
    eprintln!("{banner_prefix} ready on 127.0.0.1:{bound_port} ({mode_label}, Ctrl-C to stop)");

    tokio::pin!(shutdown);
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let (tcp, _) = match accepted {
                    Ok(pair) => pair,
                    Err(error) => {
                        eprintln!("Tunnel accept error (continuing): {error}");
                        tokio::time::sleep(Duration::from_millis(50)).await;
                        continue;
                    }
                };
                if let Some(manager) = &mux_manager {
                    let manager = Arc::clone(manager);
                    let task_cancel = listener_cancel.child_token();
                    tokio::spawn(async move {
                        if let Err(error) = bridge_mux_tcp(manager, tcp, task_cancel).await {
                            eprintln!("Tunnel connection failed: {}", error.message);
                        }
                    });
                } else {
                    let url = url.clone();
                    let tickets = tickets.clone();
                    let task_cancel = listener_cancel.child_token();
                    tokio::spawn(async move {
                        if let Err(error) = bridge_legacy(url, tickets, tcp, keepalive, task_cancel).await {
                            eprintln!("Tunnel connection failed: {}", error.message);
                        }
                    });
                }
            }
            _ = &mut shutdown => {
                listener_cancel.cancel();
                if let Some(manager) = &mux_manager {
                    manager.shutdown().await;
                }
                eprintln!("Tunnel stopped");
                return Ok(());
            }
        }
    }
}

pub async fn connect(server: &str, ticket: &str, port: u16) -> Result<()> {
    let _ = rustls::crypto::ring::default_provider().install_default();
    validate_ticket(ticket)?;
    let url = tunnel_url(server)?;
    run_tunnel_listener(
        url,
        TicketSource::Static(ticket.to_owned()),
        port,
        TunnelKeepalive::default(),
        "Cloud Local tunnel",
        None,
        async {
            let _ = tokio::signal::ctrl_c().await;
        },
    )
    .await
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
    run_tunnel_listener(
        url,
        TicketSource::Cached(cache),
        port,
        TunnelKeepalive::default(),
        "YLab Local tunnel",
        on_ready,
        async {
            let _ = tokio::signal::ctrl_c().await;
        },
    )
    .await
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        Router,
        extract::{Request, State, ws::WebSocketUpgrade},
        http::StatusCode,
        response::IntoResponse,
        routing::get,
    };
    use quarry_platform::{Authorizer, CloudLocalOptions, CloudLocals, HostedState, Principal};
    use quarry_service::QuarryService;
    use serde_json::json;
    use std::sync::atomic::AtomicUsize;
    use tokio::net::TcpListener;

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

    struct AllowAll;
    #[async_trait]
    impl Authorizer for AllowAll {
        async fn authorize(
            &self,
            _bearer: &str,
            _permission: &str,
        ) -> quarry_platform::Result<Principal> {
            Ok(Principal {
                id: "alice".into(),
                permissions: vec!["*".into()],
                roles: vec![],
            })
        }
    }

    async fn spawn_echo_backend() -> (u16, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move {
            while let Ok((mut tcp, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let mut buf = [0u8; 4096];
                    loop {
                        match tcp.read(&mut buf).await {
                            Ok(0) | Err(_) => break,
                            Ok(n) => {
                                if tcp.write_all(&buf[..n]).await.is_err() {
                                    break;
                                }
                            }
                        }
                    }
                });
            }
        });
        (port, task)
    }

    fn sha256_hex(input: &str) -> String {
        use sha2::{Digest, Sha256};
        format!("{:x}", Sha256::digest(input.as_bytes()))
    }

    async fn spawn_hosted_server(
        backend_port: u16,
        keepalive: TunnelKeepalive,
    ) -> (
        tempfile::TempDir,
        String,
        String,
        String,
        CloudLocals,
        tokio::task::JoinHandle<()>,
    ) {
        let dir = tempfile::tempdir().unwrap();
        let options: CloudLocalOptions = serde_json::from_value(json!({
            "docker_host": "tcp://127.0.0.1:2376",
            "connect_host": "127.0.0.1",
            "max_tunnels_per_user": 16,
            "max_tunnels_per_resource": 4,
        }))
        .unwrap();
        let service = Arc::new(QuarryService::new(
            dir.path().join("config.toml"),
            vec![],
            dir.path().join("runtime"),
        ));
        let locals = CloudLocals::new(options, service.clone(), dir.path().join("cloud")).unwrap();
        let ws = dir
            .path()
            .join("cloud/users")
            .join(&sha256_hex("alice")[..32])
            .join("workspace");
        std::fs::create_dir_all(&ws).unwrap();
        let ns = format!("qcl-{}", &sha256_hex("alice:echo")[..20]);
        std::fs::write(
            ws.join("connections.toml"),
            format!(
                "[echo_local]\nurl='postgresql://quarry:quarry@127.0.0.1:{backend_port}/echo'\ndb='echo'\nenv='local'\nengine='postgres'\ncloud_owner='alice'\ncloud_namespace='{ns}'\n"
            ),
        )
        .unwrap();
        let resource_id = format!("cloud:{}", &sha256_hex("alice:echo_local")[..24]);
        let alice = Principal {
            id: "alice".into(),
            permissions: vec!["*".into()],
            roles: vec![],
        };
        let ticket = locals.ticket(&alice, &resource_id).await.unwrap()["ticket"]
            .as_str()
            .unwrap()
            .to_owned();

        let state = HostedState::new(service, Arc::new(AllowAll), vec![])
            .unwrap()
            .with_cloud_local(locals.clone())
            .with_tunnel_keepalive(keepalive);
        // Map /api/db/local/tunnel -> /api/local/tunnel just like quarry-server does.
        let hosted = quarry_platform::hosted_router(state);
        let app = Router::new().fallback(axum::routing::any(move |mut req: Request| {
            let hosted = hosted.clone();
            async move {
                if let Some(tail) = req.uri().path().strip_prefix("/api/db/") {
                    *req.uri_mut() = format!("/api/{tail}").parse().unwrap();
                }
                tower::ServiceExt::oneshot(hosted, req).await.unwrap()
            }
        }));
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (
            dir,
            format!("http://{addr}"),
            ticket,
            resource_id,
            locals,
            server,
        )
    }

    #[tokio::test]
    async fn client_multiplexes_many_tcp_connections_over_single_ws_slot() {
        let (backend_port, backend) = spawn_echo_backend().await;
        let (_dir, origin, ticket, resource_id, locals, server) =
            spawn_hosted_server(backend_port, TunnelKeepalive::default()).await;

        let (ready_tx, ready_rx) = oneshot::channel();
        let shutdown = CancellationToken::new();
        let listener_shutdown = shutdown.clone();
        let ws_url = tunnel_url(&origin).unwrap();
        let client_task = tokio::spawn(async move {
            run_tunnel_listener(
                ws_url,
                TicketSource::Static(ticket),
                0,
                TunnelKeepalive::default(),
                "Test tunnel",
                Some(Box::new(move |bound_port| {
                    let _ = ready_tx.send(bound_port);
                    Ok(())
                })),
                async move { listener_shutdown.cancelled().await },
            )
            .await
            .unwrap();
        });

        let local_port = ready_rx.await.unwrap();
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        // Open 20 concurrent local TCP connections (5x higher than per-resource
        // WS slot cap of 4) — all multiplexed over the single WS!
        let mut tasks = Vec::new();
        for i in 0..20usize {
            tasks.push(tokio::spawn(async move {
                let mut tcp = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
                    .await
                    .unwrap();
                let msg = format!("mux-client-msg-{i:02}");
                tcp.write_all(msg.as_bytes()).await.unwrap();
                let mut buf = vec![0u8; msg.len()];
                tcp.read_exact(&mut buf).await.unwrap();
                assert_eq!(buf, msg.as_bytes());
            }));
        }
        for task in tasks {
            task.await.unwrap();
        }
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        shutdown.cancel();
        client_task.await.unwrap();
        tokio::time::sleep(Duration::from_millis(80)).await;
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (0, 0));
        server.abort();
        backend.abort();
    }

    #[tokio::test]
    async fn client_falls_back_to_legacy_server_without_subprotocol() {
        let (backend_port, backend) = spawn_echo_backend().await;

        #[derive(Clone)]
        struct LegacyState {
            backend_port: u16,
            upgrades: Arc<AtomicUsize>,
        }
        let upgrades = Arc::new(AtomicUsize::new(0));
        let app = Router::new()
            .route(
                "/api/db/local/tunnel",
                get(
                    |State(state): State<LegacyState>, upgrade: WebSocketUpgrade| async move {
                        state.upgrades.fetch_add(1, Ordering::SeqCst);
                        // Intentionally do NOT call `.protocols(...)` to simulate an older server.
                        let port = state.backend_port;
                        upgrade.on_upgrade(move |mut ws| async move {
                            let mut tcp = tokio::net::TcpStream::connect(("127.0.0.1", port))
                                .await
                                .unwrap();
                            let (mut r, mut w) = tcp.split();
                            let mut buf = [0u8; 4096];
                            loop {
                                tokio::select! {
                                    msg = ws.recv() => match msg {
                                        Some(Ok(axum::extract::ws::Message::Binary(b))) => {
                                            if w.write_all(&b).await.is_err() { break; }
                                        }
                                        Some(Ok(axum::extract::ws::Message::Ping(_))) => {}
                                        _ => break,
                                    },
                                    n = r.read(&mut buf) => match n {
                                        Ok(0) | Err(_) => break,
                                        Ok(n) => {
                                            if ws.send(axum::extract::ws::Message::Binary(
                                                Bytes::copy_from_slice(&buf[..n]),
                                            )).await.is_err() { break; }
                                        }
                                    }
                                }
                            }
                        })
                    },
                ),
            )
            .with_state(LegacyState {
                backend_port,
                upgrades: upgrades.clone(),
            });
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let (ready_tx, ready_rx) = oneshot::channel();
        let shutdown = CancellationToken::new();
        let listener_shutdown = shutdown.clone();
        let ws_url = tunnel_url(&format!("http://{addr}")).unwrap();
        let client_task = tokio::spawn(async move {
            run_tunnel_listener(
                ws_url,
                TicketSource::Static("qt_legacy_test".into()),
                0,
                TunnelKeepalive::default(),
                "Legacy test",
                Some(Box::new(move |port| {
                    let _ = ready_tx.send(port);
                    Ok(())
                })),
                async move { listener_shutdown.cancelled().await },
            )
            .await
            .unwrap();
        });

        let local_port = ready_rx.await.unwrap();
        for i in 0..3usize {
            let mut tcp = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
                .await
                .unwrap();
            let msg = format!("legacy-echo-{i}");
            tcp.write_all(msg.as_bytes()).await.unwrap();
            let mut buf = vec![0u8; msg.len()];
            tcp.read_exact(&mut buf).await.unwrap();
            assert_eq!(buf, msg.as_bytes());
        }
        // 1 mux probe (server omitted subprotocol) + 1 legacy startup probe + 3 per-TCP legacy connections = 5 upgrades.
        assert_eq!(upgrades.load(Ordering::SeqCst), 5);

        shutdown.cancel();
        client_task.await.unwrap();
        server.abort();
        backend.abort();
    }

    #[tokio::test]
    async fn client_auto_reconnects_and_rotates_ticket_after_drop() {
        let (backend_port, backend) = spawn_echo_backend().await;

        #[derive(Clone)]
        struct RotatingServer {
            backend_port: u16,
            valid_ticket: Arc<std::sync::Mutex<String>>,
            drop_first: Arc<CancellationToken>,
            mux_connections: Arc<AtomicUsize>,
        }

        let valid_ticket = Arc::new(std::sync::Mutex::new("qt_v1".to_owned()));
        let drop_first = Arc::new(CancellationToken::new());
        let mux_connections = Arc::new(AtomicUsize::new(0));

        let app = Router::new()
            .route(
                "/api/db/local/tunnel",
                get(
                    |State(state): State<RotatingServer>, req: Request| async move {
                        let expected = format!("Bearer {}", state.valid_ticket.lock().unwrap());
                        let auth = req
                            .headers()
                            .get("authorization")
                            .and_then(|v| v.to_str().ok())
                            .unwrap_or("");
                        if auth != expected {
                            return StatusCode::UNAUTHORIZED.into_response();
                        }
                        let (mut parts, _) = req.into_parts();
                        use axum::extract::FromRequestParts;
                        let upgrade = WebSocketUpgrade::from_request_parts(&mut parts, &())
                            .await
                            .unwrap();
                        let n = state.mux_connections.fetch_add(1, Ordering::SeqCst);
                        let port = state.backend_port;
                        let drop_first = state.drop_first.clone();
                        upgrade
                            .protocols([TUNNEL_MUX_PROTOCOL])
                            .on_upgrade(move |socket| async move {
                                let (io_mux, io_ws) = tokio::io::duplex(256 * 1024);
                                let mut conn = yamux::Connection::new(
                                    io_mux.compat(),
                                    yamux_config(64),
                                    yamux::Mode::Server,
                                );
                                let ws_bridge = async {
                                    let (mut sink, mut stream) = socket.split();
                                    let (mut r, mut w) = tokio::io::split(io_ws);
                                    let a = async {
                                        let mut buf = [0u8; 16384];
                                        while let Ok(n) = r.read(&mut buf).await {
                                            if n == 0 {
                                                break;
                                            }
                                            if sink
                                                .send(axum::extract::ws::Message::Binary(
                                                    Bytes::copy_from_slice(&buf[..n]),
                                                ))
                                                .await
                                                .is_err()
                                            {
                                                break;
                                            }
                                        }
                                    };
                                    let b = async {
                                        while let Some(Ok(msg)) = stream.next().await {
                                            if let axum::extract::ws::Message::Binary(bytes) = msg
                                                && w.write_all(&bytes).await.is_err()
                                            {
                                                break;
                                            }
                                        }
                                    };
                                    tokio::select! { _ = a => {}, _ = b => {} }
                                };
                                let mux_loop = async {
                                    while let Some(Ok(stream)) =
                                        poll_fn(|cx| conn.poll_next_inbound(cx)).await
                                    {
                                        tokio::spawn(async move {
                                            let mut tcp =
                                                tokio::net::TcpStream::connect(("127.0.0.1", port))
                                                    .await
                                                    .unwrap();
                                            let mut stream = stream.compat();
                                            let _ = tokio::io::copy_bidirectional(
                                                &mut stream,
                                                &mut tcp,
                                            )
                                            .await;
                                        });
                                    }
                                };
                                if n == 0 {
                                    tokio::select! {
                                        _ = drop_first.cancelled() => {},
                                        _ = ws_bridge => {},
                                        _ = mux_loop => {},
                                    }
                                } else {
                                    tokio::select! {
                                        _ = ws_bridge => {},
                                        _ = mux_loop => {},
                                    }
                                }
                            })
                            .into_response()
                    },
                ),
            )
            .with_state(RotatingServer {
                backend_port,
                valid_ticket: valid_ticket.clone(),
                drop_first: drop_first.clone(),
                mux_connections: mux_connections.clone(),
            });

        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        struct RotatingProvider {
            calls: AtomicUsize,
        }
        #[async_trait]
        impl TicketProvider for RotatingProvider {
            async fn issue(&self) -> Result<TicketLease> {
                let n = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
                Ok(TicketLease {
                    ticket: format!("qt_v{n}"),
                    expires_at: now_secs() + 3600,
                })
            }
        }
        let provider = Arc::new(RotatingProvider {
            calls: AtomicUsize::new(0),
        });
        let cache = Arc::new(TicketCache::new(provider.clone()));

        let (ready_tx, ready_rx) = oneshot::channel();
        let shutdown = CancellationToken::new();
        let listener_shutdown = shutdown.clone();
        let ws_url = tunnel_url(&format!("http://{addr}")).unwrap();
        let client_task = tokio::spawn(async move {
            run_tunnel_listener(
                ws_url,
                TicketSource::Cached(cache),
                0,
                TunnelKeepalive::default(),
                "Reconnect test",
                Some(Box::new(move |port| {
                    let _ = ready_tx.send(port);
                    Ok(())
                })),
                async move { listener_shutdown.cancelled().await },
            )
            .await
            .unwrap();
        });

        let local_port = ready_rx.await.unwrap();

        // 1. First request over initial mux WS works.
        let mut tcp1 = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
            .await
            .unwrap();
        tcp1.write_all(b"before-drop").await.unwrap();
        let mut buf = [0u8; 11];
        tcp1.read_exact(&mut buf).await.unwrap();
        assert_eq!(&buf, b"before-drop");
        drop(tcp1);

        // 2. Rotate server ticket to qt_v2 AND forcefully sever the first WS.
        *valid_ticket.lock().unwrap() = "qt_v2".to_owned();
        drop_first.cancel();
        tokio::time::sleep(Duration::from_millis(120)).await;

        // 3. Subsequent local TCP connection transparently reconnects, hits 401 on
        // qt_v1, refreshes to qt_v2, opens a new mux WS, and succeeds!
        let mut tcp2 = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
            .await
            .unwrap();
        tcp2.write_all(b"after-reconnect").await.unwrap();
        let mut buf2 = [0u8; 15];
        tcp2.read_exact(&mut buf2).await.unwrap();
        assert_eq!(&buf2, b"after-reconnect");
        assert_eq!(provider.calls.load(Ordering::SeqCst), 2);
        assert!(mux_connections.load(Ordering::SeqCst) >= 2);

        shutdown.cancel();
        client_task.await.unwrap();
        server.abort();
        backend.abort();
    }

    #[tokio::test]
    async fn client_keepalive_detects_silent_dead_server_and_reconnects() {
        let (backend_port, backend) = spawn_echo_backend().await;

        #[derive(Clone)]
        struct StallingServer {
            backend_port: u16,
            upgrades: Arc<AtomicUsize>,
        }
        let upgrades = Arc::new(AtomicUsize::new(0));
        let app = Router::new()
            .route(
                "/api/db/local/tunnel",
                get(
                    |State(state): State<StallingServer>, upgrade: WebSocketUpgrade| async move {
                        let n = state.upgrades.fetch_add(1, Ordering::SeqCst);
                        let port = state.backend_port;
                        upgrade.protocols([TUNNEL_MUX_PROTOCOL]).on_upgrade(
                            move |socket| async move {
                                if n == 0 {
                                    // Blackhole first WS without polling so no Pong is ever sent.
                                    let _held = socket;
                                    tokio::time::sleep(Duration::from_secs(10)).await;
                                    return;
                                }
                                let (io_mux, io_ws) = tokio::io::duplex(256 * 1024);
                                let mut conn = yamux::Connection::new(
                                    io_mux.compat(),
                                    yamux_config(64),
                                    yamux::Mode::Server,
                                );
                                let ws_bridge = async {
                                    let (mut sink, mut stream) = socket.split();
                                    let (mut r, mut w) = tokio::io::split(io_ws);
                                    let a = async {
                                        let mut buf = [0u8; 16384];
                                        while let Ok(n) = r.read(&mut buf).await {
                                            if n == 0 {
                                                break;
                                            }
                                            if sink
                                                .send(axum::extract::ws::Message::Binary(
                                                    Bytes::copy_from_slice(&buf[..n]),
                                                ))
                                                .await
                                                .is_err()
                                            {
                                                break;
                                            }
                                        }
                                    };
                                    let b = async {
                                        while let Some(Ok(msg)) = stream.next().await {
                                            if let axum::extract::ws::Message::Binary(bytes) = msg
                                                && w.write_all(&bytes).await.is_err()
                                            {
                                                break;
                                            }
                                        }
                                    };
                                    tokio::select! { _ = a => {}, _ = b => {} }
                                };
                                let mux_loop = async {
                                    while let Some(Ok(stream)) =
                                        poll_fn(|cx| conn.poll_next_inbound(cx)).await
                                    {
                                        tokio::spawn(async move {
                                            let mut tcp =
                                                tokio::net::TcpStream::connect(("127.0.0.1", port))
                                                    .await
                                                    .unwrap();
                                            let mut stream = stream.compat();
                                            let _ = tokio::io::copy_bidirectional(
                                                &mut stream,
                                                &mut tcp,
                                            )
                                            .await;
                                        });
                                    }
                                };
                                tokio::select! {
                                    _ = ws_bridge => {},
                                    _ = mux_loop => {},
                                }
                            },
                        )
                    },
                ),
            )
            .with_state(StallingServer {
                backend_port,
                upgrades: upgrades.clone(),
            });

        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let (ready_tx, ready_rx) = oneshot::channel();
        let shutdown = CancellationToken::new();
        let listener_shutdown = shutdown.clone();
        let ws_url = tunnel_url(&format!("http://{addr}")).unwrap();
        let fast_keepalive = TunnelKeepalive {
            ping_interval: Duration::from_millis(40),
            pong_timeout: Duration::from_millis(140),
            write_timeout: Duration::from_secs(2),
        };
        let client_task = tokio::spawn(async move {
            run_tunnel_listener(
                ws_url,
                TicketSource::Static("qt_keepalive_test".into()),
                0,
                fast_keepalive,
                "Keepalive test",
                Some(Box::new(move |port| {
                    let _ = ready_tx.send(port);
                    Ok(())
                })),
                async move { listener_shutdown.cancelled().await },
            )
            .await
            .unwrap();
        });

        let local_port = ready_rx.await.unwrap();
        // Wait for client's Pong timeout (~140ms) to evict the blackholed first WS
        // and supervisor to reconnect automatically to the healthy 2nd WS.
        let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
        while upgrades.load(Ordering::SeqCst) < 2 && tokio::time::Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(40)).await;
        }
        assert!(
            upgrades.load(Ordering::SeqCst) >= 2,
            "expected client keepalive to evict silent WS and reconnect"
        );

        let mut tcp = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
            .await
            .unwrap();
        tcp.write_all(b"recovered").await.unwrap();
        let mut buf = [0u8; 9];
        tcp.read_exact(&mut buf).await.unwrap();
        assert_eq!(&buf, b"recovered");

        shutdown.cancel();
        client_task.await.unwrap();
        server.abort();
        backend.abort();
    }

    #[tokio::test]
    async fn client_opens_second_stream_while_first_stream_stays_completely_idle() {
        let (backend_port, backend) = spawn_echo_backend().await;
        let (_dir, origin, ticket, resource_id, locals, server) =
            spawn_hosted_server(backend_port, TunnelKeepalive::default()).await;

        let (ready_tx, ready_rx) = oneshot::channel();
        let shutdown = CancellationToken::new();
        let listener_shutdown = shutdown.clone();
        let ws_url = tunnel_url(&origin).unwrap();
        let client_task = tokio::spawn(async move {
            run_tunnel_listener(
                ws_url,
                TicketSource::Static(ticket),
                0,
                TunnelKeepalive::default(),
                "Idle stream regression",
                Some(Box::new(move |port| {
                    let _ = ready_tx.send(port);
                    Ok(())
                })),
                async move { listener_shutdown.cancelled().await },
            )
            .await
            .unwrap();
        });

        let local_port = ready_rx.await.unwrap();

        // Keep stream #1 open and completely idle (like a pooled DB connection).
        let _idle_tcp1 = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
            .await
            .unwrap();
        tokio::time::sleep(Duration::from_millis(80)).await;

        // Open stream #2 while stream #1 produces zero traffic; must not hang!
        let mut tcp2 = tokio::net::TcpStream::connect(("127.0.0.1", local_port))
            .await
            .unwrap();
        tcp2.write_all(b"second-while-first-idle").await.unwrap();
        let mut buf = [0u8; 23];
        tokio::time::timeout(Duration::from_secs(2), tcp2.read_exact(&mut buf))
            .await
            .expect("second stream hung while first stream was idle")
            .unwrap();
        assert_eq!(&buf, b"second-while-first-idle");
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        drop(tcp2);
        drop(_idle_tcp1);
        shutdown.cancel();
        client_task.await.unwrap();
        tokio::time::sleep(Duration::from_millis(80)).await;
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (0, 0));
        server.abort();
        backend.abort();
    }
}

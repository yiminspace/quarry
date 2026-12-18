//! Cloud Local WebSocket tunnel transport: bidirectional Ping/Pong keepalive
//! with dead-peer timeout, plus optional `yamux` stream multiplexing over a
//! single persistent WebSocket (`Sec-WebSocket-Protocol: quarry-tunnel-yamux-v1`).
use axum::{
    extract::ws::{Message, WebSocket},
    http::{HeaderMap, header},
};
use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use std::{
    future::poll_fn,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio_util::{
    compat::{FuturesAsyncReadCompatExt, TokioAsyncReadCompatExt},
    sync::CancellationToken,
};

/// WebSocket subprotocol negotiated when client and server support single-WS
/// `yamux` multiplexing. Older peers omit this header and fall back cleanly to
/// one-TCP-per-WebSocket framing.
pub const TUNNEL_MUX_PROTOCOL: &str = "quarry-tunnel-yamux-v1";
pub const DEFAULT_PING_INTERVAL: Duration = Duration::from_secs(25);
pub const DEFAULT_PONG_TIMEOUT: Duration = Duration::from_secs(75);
pub const DEFAULT_WRITE_TIMEOUT: Duration = Duration::from_secs(30);
const DUPLEX_BUFFER_BYTES: usize = 256 * 1024;
const MAX_MUX_STREAMS_CEILING: usize = 1024;

#[derive(Clone, Copy, Debug)]
pub struct TunnelKeepalive {
    pub ping_interval: Duration,
    pub pong_timeout: Duration,
    pub write_timeout: Duration,
}

impl Default for TunnelKeepalive {
    fn default() -> Self {
        Self {
            ping_interval: DEFAULT_PING_INTERVAL,
            pong_timeout: DEFAULT_PONG_TIMEOUT,
            write_timeout: DEFAULT_WRITE_TIMEOUT,
        }
    }
}

/// Bounded Yamux configuration sized to fit safely inside hosted server memory
/// limits while allowing high database connection pool concurrency.
pub fn yamux_config(max_streams: usize) -> yamux::Config {
    let streams = max_streams.clamp(1, MAX_MUX_STREAMS_CEILING);
    let mut cfg = yamux::Config::default();
    cfg.set_max_num_streams(streams);
    cfg.set_max_connection_receive_window(Some(streams * yamux::DEFAULT_CREDIT as usize));
    cfg
}

/// Returns `true` when the client offered [`TUNNEL_MUX_PROTOCOL`] in
/// `Sec-WebSocket-Protocol`.
pub(crate) fn requests_mux(headers: &HeaderMap) -> bool {
    headers
        .get_all(header::SEC_WEBSOCKET_PROTOCOL)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|value| value.split(','))
        .any(|token| token.trim() == TUNNEL_MUX_PROTOCOL)
}

/// Bidirectional WebSocket ↔ byte stream bridge with periodic WS `Ping`,
/// immediate `Pong` flushing, write timeouts, and dead-peer timeout eviction.
pub(crate) async fn pump_io<IO>(socket: WebSocket, io: IO, keepalive: TunnelKeepalive)
where
    IO: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut ws_sink, mut ws_stream) = socket.split();
    let (mut io_reader, mut io_writer) = tokio::io::split(io);
    let started = Instant::now();
    let last_rx_ms = Arc::new(AtomicU64::new(0));
    let (ctrl_tx, mut ctrl_rx) = tokio::sync::mpsc::channel::<()>(8);

    let reader_last_rx = last_rx_ms.clone();
    let ws_to_io = async move {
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
                    // Tungstenite queues the matching Pong internally; signal the sink
                    // side to flush immediately even when the byte stream is idle.
                    let _ = ctrl_tx.try_send(());
                }
                Message::Pong(_) | Message::Text(_) => {
                    reader_last_rx.store(started.elapsed().as_millis() as u64, Ordering::Relaxed);
                }
                Message::Close(_) => break,
            }
        }
        let _ = io_writer.shutdown().await;
    };

    let io_to_ws = async move {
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
        _ = ws_to_io => {},
        _ = io_to_ws => {},
    }
}

/// Serve multiple concurrent TCP connections to `(host, port)` over a single
/// persistent WebSocket using `yamux` stream multiplexing.
pub(crate) async fn pump_mux(
    socket: WebSocket,
    host: String,
    port: u16,
    max_streams: usize,
    keepalive: TunnelKeepalive,
) {
    let (io_mux, io_ws) = tokio::io::duplex(DUPLEX_BUFFER_BYTES);
    let mut connection = yamux::Connection::new(
        io_mux.compat(),
        yamux_config(max_streams),
        yamux::Mode::Server,
    );
    let cancel = CancellationToken::new();

    let ws_task = pump_io(socket, io_ws, keepalive);
    let mux_task = async {
        while let Some(inbound) = poll_fn(|cx| connection.poll_next_inbound(cx)).await {
            let Ok(stream) = inbound else {
                break;
            };
            let host = host.clone();
            let stream_cancel = cancel.child_token();
            tokio::spawn(async move {
                let connected = tokio::select! {
                    _ = stream_cancel.cancelled() => return,
                    res = tokio::time::timeout(
                        Duration::from_secs(10),
                        tokio::net::TcpStream::connect((host.as_str(), port)),
                    ) => res,
                };
                let Ok(Ok(mut tcp)) = connected else {
                    return;
                };
                let _ = tcp.set_nodelay(true);
                let mut stream = stream.compat();
                tokio::select! {
                    _ = stream_cancel.cancelled() => {},
                    _ = tokio::io::copy_bidirectional(&mut stream, &mut tcp) => {},
                }
            });
        }
    };

    tokio::select! {
        _ = ws_task => {},
        _ = mux_task => {},
    }
    cancel.cancel();
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        Authorizer, CloudLocalOptions, CloudLocals, HostedState, Principal, hosted_router,
    };
    use async_trait::async_trait;
    use futures_util::StreamExt;
    use quarry_service::QuarryService;
    use serde_json::json;
    use std::task::Poll;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio_tungstenite::tungstenite::{
        Message as ClientMessage, client::IntoClientRequest, http::HeaderValue,
    };

    struct AllowAll;
    #[async_trait]
    impl Authorizer for AllowAll {
        async fn authorize(&self, _bearer: &str, _permission: &str) -> crate::Result<Principal> {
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

    async fn setup_hosted_tunnel_server(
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
            "max_tunnels_per_resource": 8,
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
            .join(&crate::hash("alice")[..32])
            .join("workspace");
        std::fs::create_dir_all(&ws).unwrap();
        let ns = format!("qcl-{}", &crate::hash("alice:echo")[..20]);
        std::fs::write(
            ws.join("connections.toml"),
            format!(
                "[echo_local]\nurl='postgresql://quarry:quarry@127.0.0.1:{backend_port}/echo'\ndb='echo'\nenv='local'\nengine='postgres'\ncloud_owner='alice'\ncloud_namespace='{ns}'\n"
            ),
        )
        .unwrap();
        let resource_id = format!("cloud:{}", &crate::hash("alice:echo_local")[..24]);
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
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, hosted_router(state)).await;
        });
        (
            dir,
            format!("ws://{addr}/api/local/tunnel"),
            ticket,
            resource_id,
            locals,
            server,
        )
    }

    #[tokio::test]
    async fn server_keepalive_evicts_unresponsive_peer_and_releases_slot() {
        let (backend_port, backend) = spawn_echo_backend().await;
        let keepalive = TunnelKeepalive {
            ping_interval: Duration::from_millis(40),
            pong_timeout: Duration::from_millis(140),
            write_timeout: Duration::from_secs(2),
        };
        let (_dir, ws_url, ticket, resource_id, locals, server) =
            setup_hosted_tunnel_server(backend_port, keepalive).await;

        let mut req = ws_url.into_client_request().unwrap();
        req.headers_mut().insert(
            "Authorization",
            HeaderValue::from_str(&format!("Bearer {ticket}")).unwrap(),
        );
        // Connect as a peer that never reads or answers Ping frames (simulating
        // a frozen/half-open client after laptop sleep or network drop).
        let (client_ws, response) = tokio_tungstenite::connect_async(req).await.unwrap();
        assert!(response.headers().get("sec-websocket-protocol").is_none());
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        // Keep `client_ws` alive without polling it so no Pong is ever sent.
        tokio::time::sleep(Duration::from_millis(350)).await;
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (0, 0));

        drop(client_ws);
        server.abort();
        backend.abort();
    }

    #[tokio::test]
    async fn server_keepalive_keeps_responsive_idle_legacy_peer_alive() {
        let (backend_port, backend) = spawn_echo_backend().await;
        let keepalive = TunnelKeepalive {
            ping_interval: Duration::from_millis(40),
            pong_timeout: Duration::from_millis(140),
            write_timeout: Duration::from_secs(2),
        };
        let (_dir, ws_url, ticket, resource_id, locals, server) =
            setup_hosted_tunnel_server(backend_port, keepalive).await;

        let mut req = ws_url.into_client_request().unwrap();
        req.headers_mut().insert(
            "Authorization",
            HeaderValue::from_str(&format!("Bearer {ticket}")).unwrap(),
        );
        let (mut client_ws, _) = tokio_tungstenite::connect_async(req).await.unwrap();
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        // Actively poll the stream (matching both new and legacy tungstenite clients,
        // where read() flushes queued Pongs) across multiple ping intervals.
        let mut pings = 0usize;
        let deadline = tokio::time::Instant::now() + Duration::from_millis(240);
        while tokio::time::Instant::now() < deadline {
            if let Ok(Some(Ok(ClientMessage::Ping(_)))) =
                tokio::time::timeout(Duration::from_millis(60), client_ws.next()).await
            {
                pings += 1;
            }
        }
        assert!(pings >= 2, "expected server pings, saw {pings}");
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        // Verify byte transport still works after idle keepalive period.
        client_ws
            .send(ClientMessage::Binary(Bytes::from_static(b"hello-legacy")))
            .await
            .unwrap();
        let mut received = Vec::new();
        while received.len() < b"hello-legacy".len() {
            match client_ws.next().await.unwrap().unwrap() {
                ClientMessage::Binary(b) => received.extend_from_slice(&b),
                ClientMessage::Ping(_) | ClientMessage::Pong(_) => {}
                other => panic!("unexpected frame: {other:?}"),
            }
        }
        assert_eq!(received, b"hello-legacy");

        drop(client_ws);
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (0, 0));
        server.abort();
        backend.abort();
    }

    #[tokio::test]
    async fn yamux_multiplexing_serves_many_streams_over_single_tunnel_slot() {
        let (backend_port, backend) = spawn_echo_backend().await;
        let (_dir, ws_url, ticket, resource_id, locals, server) =
            setup_hosted_tunnel_server(backend_port, TunnelKeepalive::default()).await;

        let mut req = ws_url.into_client_request().unwrap();
        req.headers_mut().insert(
            "Authorization",
            HeaderValue::from_str(&format!("Bearer {ticket}")).unwrap(),
        );
        req.headers_mut().insert(
            "Sec-WebSocket-Protocol",
            HeaderValue::from_static(TUNNEL_MUX_PROTOCOL),
        );
        let (client_ws, response) = tokio_tungstenite::connect_async(req).await.unwrap();
        assert_eq!(
            response
                .headers()
                .get("sec-websocket-protocol")
                .and_then(|v| v.to_str().ok()),
            Some(TUNNEL_MUX_PROTOCOL)
        );
        // Only ONE TunnelSlot is consumed regardless of how many streams we open!
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        let (io_mux, io_ws) = tokio::io::duplex(256 * 1024);
        let (mut ws_sink, mut ws_stream) = client_ws.split();
        let (mut io_r, mut io_w) = tokio::io::split(io_ws);
        let ws_bridge = tokio::spawn(async move {
            let a = async {
                let mut buf = vec![0u8; 32 * 1024];
                while let Ok(n) = io_r.read(&mut buf).await {
                    if n == 0 {
                        break;
                    }
                    if ws_sink
                        .send(ClientMessage::Binary(Bytes::copy_from_slice(&buf[..n])))
                        .await
                        .is_err()
                    {
                        break;
                    }
                }
            };
            let b = async {
                while let Some(Ok(msg)) = ws_stream.next().await {
                    if let ClientMessage::Binary(bytes) = msg
                        && io_w.write_all(&bytes).await.is_err()
                    {
                        break;
                    }
                }
            };
            tokio::select! { _ = a => {}, _ = b => {} }
        });

        let mut conn =
            yamux::Connection::new(io_mux.compat(), yamux_config(64), yamux::Mode::Client);
        let (open_tx, mut open_rx) =
            tokio::sync::mpsc::channel::<tokio::sync::oneshot::Sender<yamux::Stream>>(64);
        let driver = tokio::spawn(async move {
            let mut pending: Option<tokio::sync::oneshot::Sender<yamux::Stream>> = None;
            let _ = poll_fn(|cx| {
                loop {
                    loop {
                        match conn.poll_next_inbound(cx) {
                            Poll::Ready(Some(Ok(_))) => {}
                            Poll::Ready(Some(Err(_))) | Poll::Ready(None) => return Poll::Ready(()),
                            Poll::Pending => break,
                        }
                    }
                    let mut opened_any = false;
                    loop {
                        if pending.is_none() {
                            match open_rx.poll_recv(cx) {
                                Poll::Ready(Some(tx)) => pending = Some(tx),
                                Poll::Ready(None) => return Poll::Ready(()),
                                Poll::Pending => break,
                            }
                        }
                        if let Some(tx) = pending.take() {
                            match conn.poll_new_outbound(cx) {
                                Poll::Ready(Ok(stream)) => {
                                    let _ = tx.send(stream);
                                    opened_any = true;
                                }
                                Poll::Ready(Err(_)) => return Poll::Ready(()),
                                Poll::Pending => {
                                    pending = Some(tx);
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
        });

        // Open 24 concurrent streams (> per-resource cap of 8!) over that 1 WS slot.
        let mut handles = Vec::new();
        for i in 0..24usize {
            let open_tx = open_tx.clone();
            handles.push(tokio::spawn(async move {
                let (tx, rx) = tokio::sync::oneshot::channel();
                open_tx.send(tx).await.unwrap();
                let mut stream = rx.await.unwrap().compat();
                let payload = format!("stream-payload-{i:03}");
                stream.write_all(payload.as_bytes()).await.unwrap();
                stream.flush().await.unwrap();
                let mut resp = vec![0u8; payload.len()];
                stream.read_exact(&mut resp).await.unwrap();
                assert_eq!(resp, payload.as_bytes());
                let _ = stream.shutdown().await;
            }));
        }
        for handle in handles {
            handle.await.unwrap();
        }
        // Still only 1 slot consumed during all 24 concurrent DB streams!
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (1, 1));

        drop(open_tx);
        let _ = driver.await;
        ws_bridge.abort();
        tokio::time::sleep(Duration::from_millis(80)).await;
        assert_eq!(locals.active_tunnel_counts("alice", &resource_id), (0, 0));
        server.abort();
        backend.abort();
    }
}

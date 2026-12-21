use crate::{store::Profile, transport, Core};
use serde::Serialize;
use serde_json::{json, Value};
use std::sync::Weak;
use std::{
    process::Stdio,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    process::Child,
    sync::watch,
};

#[derive(Clone, Serialize)]
pub struct Status {
    pub kind: String,
    pub state: String,
    pub local_port: u16,
    pub remote_port: u16,
    pub background: bool,
}
pub struct Managed {
    pub status: Arc<Mutex<Status>>,
    stop: watch::Sender<bool>,
    join: Option<tokio::task::JoinHandle<()>>,
}

pub struct HarnessIdentity {
    pub core: Weak<Core>,
    pub scope: String,
    pub pid: u64,
}
impl HarnessIdentity {
    fn matches(&self, value: &Value, local: u16, remote: u16) -> bool {
        value["running"] == true
            && value["pid"] == self.pid
            && value["local_port"] == local
            && value["port"] == remote
    }
    async fn verify(&self, p: &Profile, local: u16, remote: u16) -> Result<bool, String> {
        let core = self.core.upgrade().ok_or("工作台已退出")?;
        let value = tokio::time::timeout(
            Duration::from_secs(15),
            core.call(p, &self.scope, "harness_status", json!({}), 12),
        )
        .await
        .map_err(|_| "服务状态检查超时")??;
        Ok(self.matches(&value, local, remote))
    }
}
impl Drop for Managed {
    fn drop(&mut self) {
        let _ = self.stop.send(true);
        if let Some(join) = self.join.take() {
            join.abort();
        }
    }
}

enum ForwardError {
    PortBusy(String),
    Other(String),
}
impl ForwardError {
    fn into_message(self) -> String {
        match self {
            Self::PortBusy(msg) | Self::Other(msg) => msg,
        }
    }
}
fn is_remote_port_busy(lines: &[String]) -> bool {
    lines.iter().any(|line| {
        let lower = line.to_ascii_lowercase();
        lower.contains("remote port forwarding failed")
            || lower.contains("forwarding failed for listen port")
    })
}
fn classify_forward_error(lines: &[String], reverse: bool, remote: u16) -> String {
    if reverse && remote > 0 && is_remote_port_busy(lines) {
        return format!("板卡代理端口 {remote} 已被占用");
    }
    let detail = lines.iter().rev().find_map(|line| {
        let trimmed = line.trim();
        let lower = trimmed.to_ascii_lowercase();
        if trimmed.is_empty()
            || lower.starts_with("debug1:")
            || lower.starts_with("debug2:")
            || lower.starts_with("debug3:")
            || lower.starts_with("authenticated to ")
        {
            None
        } else {
            Some(trimmed)
        }
    });
    if let Some(line) = detail {
        let lower = line.to_ascii_lowercase();
        if lower.contains("host key verification failed") {
            return "主机指纹校验失败，请先在 SSH 终端确认设备指纹".into();
        }
        if lower.contains("permission denied") {
            return "SSH 认证失败，请检查用户名和私钥授权".into();
        }
        if lower.contains("connection refused") || lower.contains("timed out") {
            return "无法连接板卡 SSH 端口，请检查设备网络和端口号".into();
        }
        let summary: String = line.chars().take(160).collect();
        return format!("SSH 转发未建立：{summary}");
    }
    "SSH 转发未建立，请检查端口、密钥和主机指纹".into()
}

async fn forward(
    p: &Profile,
    local: u16,
    remote: u16,
    reverse: bool,
) -> Result<(Child, u16), ForwardError> {
    if reverse {
        tokio::time::timeout(
            Duration::from_secs(3),
            tokio::net::TcpStream::connect(("127.0.0.1", local)),
        )
        .await
        .map_err(|_| ForwardError::Other("本机代理连接超时".into()))?
        .map_err(|_| ForwardError::Other("本机代理端口不可用".into()))?;
    }
    let mut c = transport::ssh(p, true);
    let mapping = if reverse {
        format!("127.0.0.1:{remote}:127.0.0.1:{local}")
    } else {
        format!("127.0.0.1:{local}:127.0.0.1:{remote}")
    };
    c.args([
        "-N",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "LogLevel=DEBUG1",
        if reverse { "-R" } else { "-L" },
        &mapping,
    ]);
    transport::destination(&mut c, p);
    c.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    let spawned = c.spawn();
    let mut child = spawned.map_err(|e| ForwardError::Other(e.to_string()))?;
    let Some(stderr) = child.stderr.take() else {
        return Err(ForwardError::Other("SSH 日志不可用".into()));
    };
    let mut reader = BufReader::new(stderr).lines();
    let ready = async {
        let mut lines = Vec::new();
        loop {
            let next = reader.next_line().await;
            let Some(line) = next.map_err(|e| ForwardError::Other(e.to_string()))? else {
                break;
            };
            if reverse && line.contains("Allocated port ") {
                let port = line
                    .split("Allocated port ")
                    .nth(1)
                    .and_then(|v| v.split_whitespace().next())
                    .and_then(|v| v.parse::<u16>().ok())
                    .ok_or_else(|| ForwardError::Other("SSH 分配端口无效".into()))?;
                return Ok(port);
            }
            if reverse && remote > 0 && line.contains("remote forward success") {
                return Ok(remote);
            }
            if !reverse && line.contains("Local forwarding listening on 127.0.0.1 port") {
                return Ok(remote);
            }
            if lines.len() >= 64 {
                lines.remove(0);
            }
            lines.push(line);
        }
        let msg = classify_forward_error(&lines, reverse, remote);
        if reverse && remote > 0 && is_remote_port_busy(&lines) {
            Err(ForwardError::PortBusy(msg))
        } else {
            Err(ForwardError::Other(msg))
        }
    };
    let port = tokio::time::timeout(Duration::from_secs(20), ready)
        .await
        .map_err(|_| ForwardError::Other("SSH 转发建立超时".into()))??;
    tokio::spawn(async move { while matches!(reader.next_line().await, Ok(Some(_))) {} });
    Ok((child, port))
}

impl Managed {
    pub async fn start(
        p: Profile,
        local: u16,
        remote: u16,
        reverse: bool,
        background: bool,
        identity: Option<HarnessIdentity>,
    ) -> Result<Self, String> {
        let (mut child, remote) = match forward(&p, local, remote, reverse).await {
            Ok(pair) => pair,
            Err(ForwardError::PortBusy(_)) if reverse && remote > 0 => {
                let fallback = forward(&p, local, 0, true).await;
                fallback.map_err(ForwardError::into_message)?
            }
            Err(err) => return Err(err.into_message()),
        };
        let status = Arc::new(Mutex::new(Status {
            kind: if reverse { "proxy" } else { "harness" }.into(),
            state: "已连接".into(),
            local_port: local,
            remote_port: remote,
            background,
        }));
        let shared = status.clone();
        let (stop, mut cancel) = watch::channel(false);
        let join = tokio::spawn(async move {
            let mut delay = 1;
            let mut checked = tokio::time::Instant::now();
            let mut final_state = "已停止";
            loop {
                tokio::select! {
                    _=cancel.changed()=>break,
                    _=tokio::time::sleep(Duration::from_secs(2))=>{}
                }
                let alive = matches!(child.try_wait(), Ok(None));
                if let Some(identity) = &identity {
                    if !alive || checked.elapsed() >= Duration::from_secs(15) {
                        let verified = tokio::select! { _=cancel.changed()=>break, result=identity.verify(&p,local,remote)=>result };
                        checked = tokio::time::Instant::now();
                        match verified {
                            Ok(true) => {
                                shared.lock().unwrap().state = "已连接".into();
                            }
                            Ok(false) => {
                                final_state = "板卡服务已停止或更换，请重新打开";
                                break;
                            }
                            Err(_) => {
                                shared.lock().unwrap().state =
                                    "暂时无法确认原板卡服务，等待恢复".into();
                                continue;
                            }
                        }
                    }
                }
                if alive {
                    if reverse {
                        let reachable = matches!(
                            tokio::time::timeout(
                                Duration::from_secs(2),
                                tokio::net::TcpStream::connect(("127.0.0.1", local))
                            )
                            .await,
                            Ok(Ok(_))
                        );
                        shared.lock().unwrap().state = if reachable {
                            "已连接"
                        } else {
                            "本机代理不可用"
                        }
                        .into();
                    }
                    continue;
                }
                shared.lock().unwrap().state = format!("连接中断，{delay} 秒后重连");
                let attempt = async {
                    tokio::time::sleep(Duration::from_secs(delay)).await;
                    forward(&p, local, remote, reverse).await
                };
                tokio::select! {
                    _=cancel.changed()=>break,
                    result=attempt=>match result {
                        Ok((replacement,_))=>{child=replacement;delay=1;shared.lock().unwrap().state="已连接".into();}
                        Err(_)=>{delay=(delay*2).min(30);}
                    }
                }
            }
            let _ = child.kill().await;
            let _ = child.wait().await;
            shared.lock().unwrap().state = final_state.into();
        });
        Ok(Self {
            status,
            stop,
            join: Some(join),
        })
    }
    pub async fn stop(mut self) {
        let _ = self.stop.send(true);
        if let Some(join) = self.join.take() {
            let _ = join.await;
        }
    }
}

pub fn free_port() -> Result<u16, String> {
    std::net::TcpListener::bind(("127.0.0.1", 0))
        .and_then(|l| l.local_addr())
        .map(|a| a.port())
        .map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn harness_reconnection_requires_original_process_and_ports() {
        let identity = HarnessIdentity {
            core: Weak::new(),
            scope: "a".repeat(32),
            pid: 42,
        };
        let mut info = json!({"running":true,"pid":42,"local_port":3000,"port":4000});
        assert!(identity.matches(&info, 3000, 4000));
        info["pid"] = json!(43);
        assert!(!identity.matches(&info, 3000, 4000));
        info["pid"] = json!(42);
        info["port"] = json!(4001);
        assert!(!identity.matches(&info, 3000, 4000));
        info["port"] = json!(4000);
        info["running"] = json!(false);
        assert!(!identity.matches(&info, 3000, 4000));
    }
    #[test]
    fn detects_remote_port_busy_and_formats_clear_reason() {
        let lines = vec![
            "debug1: remote forward failure for: listen 43795, connect 127.0.0.1:7890".into(),
            "Error: remote port forwarding failed for listen port 43795".into(),
        ];
        assert!(is_remote_port_busy(&lines));
        let msg = classify_forward_error(&lines, true, 43795);
        assert!(msg.contains("43795") && msg.contains("已被占用"));
    }
    #[test]
    fn classifies_host_key_and_auth_forward_errors() {
        let host_key = vec!["Host key verification failed.".into()];
        assert!(!is_remote_port_busy(&host_key));
        let host_msg = classify_forward_error(&host_key, true, 43795);
        assert!(host_msg.contains("指纹"));
        let denied = vec!["user@host: Permission denied (publickey).".into()];
        let auth_msg = classify_forward_error(&denied, true, 0);
        assert!(auth_msg.contains("认证失败"));
    }
}

// Shared by the desktop app and the stackpad-cli console companion.
use std::{io::{BufRead, BufReader, Read, Write}, net::{SocketAddr, TcpStream, ToSocketAddrs}, path::PathBuf, sync::atomic::{AtomicU64, Ordering}, time::{Duration, SystemTime, UNIX_EPOCH}};
use serde_json::Value;

pub const ENGINE: &str = "127.0.0.1:48731";
static NONCE_COUNTER: AtomicU64 = AtomicU64::new(1);

// Tray and error texts follow the Windows display language.
pub fn korean() -> bool {
    sys_locale::get_locale().map(|locale| locale.to_lowercase().starts_with("ko")).unwrap_or(false)
}

pub fn text(ko: &str, en: &str) -> String {
    if korean() { ko.into() } else { en.into() }
}

pub fn config_dir() -> Option<PathBuf> {
    std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")).map(|dir| PathBuf::from(dir).join(".config").join("stackpad"))
}

fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ];
    let mut h: [u32; 8] = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    let mut msg = data.to_vec();
    let bit_len = (data.len() as u64) * 8;
    msg.push(0x80);
    while (msg.len() % 64) != 56 { msg.push(0); }
    msg.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 { w[i] = u32::from_be_bytes([chunk[i*4], chunk[i*4+1], chunk[i*4+2], chunk[i*4+3]]); }
        for i in 16..64 {
            let s0 = w[i-15].rotate_right(7) ^ w[i-15].rotate_right(18) ^ (w[i-15] >> 3);
            let s1 = w[i-2].rotate_right(17) ^ w[i-2].rotate_right(19) ^ (w[i-2] >> 10);
            w[i] = w[i-16].wrapping_add(s0).wrapping_add(w[i-7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);
            hh = g; g = f; f = e; e = d.wrapping_add(temp1); d = c; c = b; b = a; a = temp1.wrapping_add(temp2);
        }
        for (slot, val) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) { *slot = slot.wrapping_add(val); }
    }
    let mut out = [0u8; 32];
    for (i, word) in h.iter().enumerate() { out[i*4..i*4+4].copy_from_slice(&word.to_be_bytes()); }
    out
}

pub fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String {
    let mut k = [0u8; 64];
    if key.len() > 64 { k[..32].copy_from_slice(&sha256(key)); } else { k[..key.len()].copy_from_slice(key); }
    let mut ipad = [0x36u8; 64];
    let mut opad = [0x5cu8; 64];
    for i in 0..64 { ipad[i] ^= k[i]; opad[i] ^= k[i]; }
    let mut inner = Vec::with_capacity(64 + msg.len());
    inner.extend_from_slice(&ipad);
    inner.extend_from_slice(msg);
    let inner_hash = sha256(&inner);
    let mut outer = [0u8; 96];
    outer[..64].copy_from_slice(&opad);
    outer[64..].copy_from_slice(&inner_hash);
    sha256(&outer).iter().map(|b| format!("{b:02x}")).collect()
}

fn constant_time_eq(a: &str, b: &str) -> bool {
    if a.len() != b.len() { return false; }
    a.bytes().zip(b.bytes()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

pub fn fresh_nonce() -> String {
    let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    let seq = NONCE_COUNTER.fetch_add(1, Ordering::Relaxed);
    format!("{nanos:x}-{}-{seq:x}", std::process::id())
}

/// Returns Ok(true) only if the listener proves it holds the user's control token.
pub enum EngineConnectionError { Unavailable, Unverified }

pub fn control_proof(key: &str, method: &str, target: &str, body: &str) -> String {
    let stamp = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_secs());
    let nonce = fresh_nonce();
    let message = format!("stackpad-control-v1\n{stamp}\n{nonce}\n{method}\n{target}\n{body}");
    let digest = hmac_sha256_hex(key.as_bytes(), message.as_bytes());
    format!("{stamp}:{nonce}:{digest}")
}

pub fn connect_verified(address: &str, key: &str) -> Result<TcpStream, EngineConnectionError> {
    use EngineConnectionError::{Unavailable, Unverified};
    let target: SocketAddr = address.to_socket_addrs().map_err(|_| Unavailable)?
        .find(|entry| entry.ip().is_loopback()).ok_or(Unavailable)?;
    let mut stream = TcpStream::connect_timeout(&target, Duration::from_millis(800)).map_err(|_| Unavailable)?;
    if key.is_empty() { return Err(Unverified); }
    stream.set_read_timeout(Some(Duration::from_secs(2))).map_err(|_| Unverified)?;
    stream.set_write_timeout(Some(Duration::from_secs(2))).map_err(|_| Unverified)?;
    let nonce = fresh_nonce();
    let request = format!("GET /api/health?nonce={nonce} HTTP/1.1\r\nHost: {address}\r\nConnection: keep-alive\r\n\r\n");
    stream.write_all(request.as_bytes()).map_err(|_| Unverified)?;
    let mut reply = BufReader::new((&mut stream).take(8192));
    let mut line = String::new();
    reply.read_line(&mut line).map_err(|_| Unverified)?;
    if !line.starts_with("HTTP/1.1 200 ") { return Err(Unverified); }
    let mut length = None;
    loop {
        line.clear();
        if reply.read_line(&mut line).map_err(|_| Unverified)? == 0 { return Err(Unverified); }
        if line == "\r\n" { break; }
        if let Some((name, value)) = line.split_once(':') {
            if name.eq_ignore_ascii_case("content-length") { length = value.trim().parse::<usize>().ok(); }
        }
    }
    let mut body = vec![0; length.filter(|n| *n <= 4096).ok_or(Unverified)?];
    reply.read_exact(&mut body).map_err(|_| Unverified)?;
    let data: Value = serde_json::from_slice(&body).map_err(|_| Unverified)?;
    let expected = hmac_sha256_hex(key.as_bytes(), format!("stackpad-health-v1\n{nonce}").as_bytes());
    if data["app"].as_str() != Some("stackpad") ||
        !data["proof"].as_str().is_some_and(|proof| constant_time_eq(proof, &expected)) {
        return Err(Unverified);
    }
    Ok(stream)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn hmac_sha256_matches_rfc4231_vector() {
        let got = hmac_sha256_hex(b"Jefe", b"what do ya want for nothing?");
        assert_eq!(got, "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843");
    }

    #[test]
    fn verify_engine_health_rejects_impostor_without_proof() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap().to_string();
        let handle = std::thread::spawn(move || {
            let (mut sock, _) = listener.accept().unwrap();
            let mut buf = [0u8; 512];
            let _ = sock.read(&mut buf);
            let body = r#"{"app":"stackpad","version":"1.0.0"}"#;
            let resp = format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
            let _ = sock.write_all(resp.as_bytes());
        });
        assert!(connect_verified(&addr, "secret-token").is_err());
        handle.join().unwrap();
    }

    #[test]
    fn verify_engine_health_accepts_valid_hmac_proof() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap().to_string();
        let handle = std::thread::spawn(move || {
            let (mut sock, _) = listener.accept().unwrap();
            let mut buf = [0u8; 512];
            let n = sock.read(&mut buf).unwrap();
            let req = String::from_utf8_lossy(&buf[..n]);
            let nonce = req.split("nonce=").nth(1).unwrap().split_whitespace().next().unwrap();
            let proof = hmac_sha256_hex(b"secret-token", format!("stackpad-health-v1\n{nonce}").as_bytes());
            let body = format!(r#"{{"app":"stackpad","version":"1.0.0","proof":"{proof}"}}"#);
            let resp = format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
            let _ = sock.write_all(resp.as_bytes());
        });
        assert!(connect_verified(&addr, "secret-token").is_ok());
        handle.join().unwrap();
    }
}

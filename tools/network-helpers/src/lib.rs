//! Shared code for DOCSight's ICMP helpers.
//!
//! Both binaries are installed setuid root. They open their raw sockets first,
//! then drop root for good before resolving names or reading any packet.

use socket2::{Domain, Protocol, SockAddr, Socket, Type};
use std::io::{self, ErrorKind};
use std::mem::MaybeUninit;
use std::net::{IpAddr, SocketAddr, ToSocketAddrs};
use std::process::ExitCode;
use std::time::{Duration, Instant};

const PAYLOAD_SIZE: usize = 32;

/// Raw ICMPv4 and ICMPv6 sockets; a family the host lacks stays `None`.
pub struct RawSockets {
    v4: Option<Socket>,
    v6: Option<Socket>,
}

impl RawSockets {
    /// Open both families while privileged, then permanently drop root.
    /// Fails only when neither family can be opened or the drop fails.
    pub fn open_and_drop_privileges() -> Result<Self, String> {
        let v4 = Socket::new(Domain::IPV4, Type::RAW, Some(Protocol::ICMPV4));
        let v6 = Socket::new(Domain::IPV6, Type::RAW, Some(Protocol::ICMPV6));
        // Dropping supplementary groups and setting real, effective and saved
        // gid and uid leaves no way back to root's privileges.
        if unsafe { libc::geteuid() } == 0 {
            if unsafe { libc::setgroups(0, std::ptr::null()) } != 0 {
                return Err(format!("setgroups: {}", io::Error::last_os_error()));
            }
            let gid = unsafe { libc::getgid() };
            if unsafe { libc::setresgid(gid, gid, gid) } != 0 {
                return Err(format!("setresgid: {}", io::Error::last_os_error()));
            }
        }
        let uid = unsafe { libc::getuid() };
        if unsafe { libc::setresuid(uid, uid, uid) } != 0 {
            return Err(format!("setresuid: {}", io::Error::last_os_error()));
        }
        match (v4, v6) {
            (Err(err), Err(_)) => Err(format!("socket: {err}")),
            (v4, v6) => Ok(Self {
                v4: v4.ok(),
                v6: v6.ok(),
            }),
        }
    }

    pub fn for_addr(&self, addr: &SocketAddr) -> Option<&Socket> {
        match addr {
            SocketAddr::V4(_) => self.v4.as_ref(),
            SocketAddr::V6(_) => self.v6.as_ref(),
        }
    }
}

/// Common start of both helpers: open the sockets, drop root, answer
/// `--check`, then split `<host> [extra...]`. `Err` carries the exit code.
pub fn start(usage: &str, max_extra: usize) -> Result<(RawSockets, String, Vec<String>), ExitCode> {
    let sockets = RawSockets::open_and_drop_privileges().map_err(fail)?;
    let (host, extra) = split_args(std::env::args().skip(1), usage, max_extra)?;
    Ok((sockets, host, extra))
}

fn split_args(
    mut args: impl Iterator<Item = String>,
    usage: &str,
    max_extra: usize,
) -> Result<(String, Vec<String>), ExitCode> {
    let host = args.next().ok_or_else(|| fail(usage))?;
    if host == "--check" {
        if args.next().is_some() {
            return Err(fail(usage));
        }
        println!("ok");
        return Err(ExitCode::SUCCESS);
    }
    let extra: Vec<String> = args.collect();
    if extra.len() > max_extra {
        return Err(fail(usage));
    }
    Ok((host, extra))
}

/// Resolve `host` (AF_UNSPEC, resolver order). Keeps IPv6 scope ids.
pub fn resolve(host: &str) -> Result<Vec<SocketAddr>, ExitCode> {
    (host, 0)
        .to_socket_addrs()
        .map(Iterator::collect)
        .map_err(fail)
}

/// Optional integer argument in `1..=max`; `default` when it is absent.
pub fn parse_arg(
    value: Option<&String>,
    default: u64,
    max: u64,
    error: &str,
) -> Result<u64, ExitCode> {
    value
        .map_or(Some(default), |v| {
            v.parse().ok().filter(|v| (1..=max).contains(v))
        })
        .ok_or_else(|| fail(error))
}

/// Optional timeout argument in milliseconds, 2000 by default, at most 60 s.
pub fn parse_timeout(value: Option<&String>) -> Result<Duration, ExitCode> {
    parse_arg(value, 2000, 60_000, "invalid timeout_ms").map(Duration::from_millis)
}

pub fn fail(message: impl std::fmt::Display) -> ExitCode {
    eprintln!("{message}");
    ExitCode::from(2)
}

pub fn format_ms(rtt: Duration) -> String {
    format!("{:.2}", rtt.as_secs_f64() * 1000.0)
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Reply {
    /// Echo Reply from the target.
    Reached,
    /// Time Exceeded from a router on the path.
    Hop,
}

/// Send one Echo Request to `dest`.
pub fn send_echo(sock: &Socket, dest: &SocketAddr, ident: u16, seq: u16) -> io::Result<()> {
    sock.send_to(
        &echo_request(dest.is_ipv6(), ident, seq),
        &SockAddr::from(*dest),
    )
    .map(drop)
}

/// Wait until `deadline` for the next reply to any of our requests to `dest`:
/// its kind, sequence number and sender. `None` once the deadline passed.
pub fn next_reply(
    sock: &Socket,
    dest: &SocketAddr,
    ident: u16,
    deadline: Instant,
) -> Option<(Reply, u16, IpAddr)> {
    let mut buf = [MaybeUninit::<u8>::uninit(); 2048];
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        // socket2 turns a timeout below 1 µs into 0, which SO_RCVTIMEO reads as "wait forever".
        if remaining < Duration::from_micros(1) || sock.set_read_timeout(Some(remaining)).is_err() {
            return None;
        }
        let (len, from) = match sock.recv_from(&mut buf) {
            Ok(received) => received,
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Err(_) => return None,
        };
        // SAFETY: recv_from initialized the first `len` bytes.
        let data = unsafe { std::slice::from_raw_parts(buf.as_ptr().cast::<u8>(), len) };
        // A packet without a sender address cannot be checked: drop it.
        let Some(from) = from.as_socket().map(|addr| addr.ip()) else {
            continue;
        };
        match classify(data, dest.ip(), ident) {
            // An Echo Reply counts only from the destination itself.
            Some((Reply::Reached, _)) if from != dest.ip() => {}
            Some((reply, seq)) => return Some((reply, seq, from)),
            None => {}
        }
    }
}

/// Send one Echo Request and wait for the matching reply until `deadline`.
/// `Err` means the request could not be sent; `Ok(None)` means no reply.
pub fn probe(
    sock: &Socket,
    dest: &SocketAddr,
    ident: u16,
    seq: u16,
    deadline: Instant,
) -> io::Result<Option<(Reply, IpAddr, Duration)>> {
    let start = Instant::now();
    send_echo(sock, dest, ident, seq)?;
    while let Some((reply, got, from)) = next_reply(sock, dest, ident, deadline) {
        if got == seq {
            return Ok(Some((reply, from, start.elapsed())));
        }
    }
    Ok(None)
}

fn echo_request(v6: bool, ident: u16, seq: u16) -> [u8; 8 + PAYLOAD_SIZE] {
    let mut packet = [0u8; 8 + PAYLOAD_SIZE];
    packet[0] = icmp_types(v6).0;
    packet[4..6].copy_from_slice(&ident.to_be_bytes());
    packet[6..8].copy_from_slice(&seq.to_be_bytes());
    // The kernel fills the ICMPv6 checksum on raw ICMPv6 sockets.
    if !v6 {
        let checksum = checksum(&packet);
        packet[2..4].copy_from_slice(&checksum.to_be_bytes());
    }
    packet
}

fn checksum(data: &[u8]) -> u16 {
    let mut sum: u32 = data
        .chunks(2)
        .map(|pair| u32::from(u16::from_be_bytes([pair[0], *pair.get(1).unwrap_or(&0)])))
        .sum();
    while sum > 0xffff {
        sum = (sum & 0xffff) + (sum >> 16);
    }
    !(sum as u16)
}

/// ICMP message types (echo request, echo reply, time exceeded) per family.
fn icmp_types(v6: bool) -> (u8, u8, u8) {
    if v6 { (128, 129, 3) } else { (8, 0, 11) }
}

/// Match a received message against our requests (`ident`) to `dest` and
/// return its kind and sequence number. Raw ICMPv4 sockets deliver the IPv4
/// header, raw ICMPv6 sockets only the ICMPv6 message. A Time Exceeded message
/// (code 0: hop limit) quotes our request, IP header included, after its own
/// 8-byte header.
fn classify(buf: &[u8], dest: IpAddr, ident: u16) -> Option<(Reply, u16)> {
    let v6 = dest.is_ipv6();
    let (echo_request, echo_reply, time_exceeded) = icmp_types(v6);
    let [i0, i1] = ident.to_be_bytes();
    let ours = |message: &[u8], kind: u8| match message {
        [k, 0, _, _, a, b, s0, s1, ..] if *k == kind && [*a, *b] == [i0, i1] => {
            Some(u16::from_be_bytes([*s0, *s1]))
        }
        _ => None,
    };
    let icmp = if v6 { buf } else { skip_ipv4_header(buf)? };
    if let Some(seq) = ours(icmp, echo_reply) {
        return Some((Reply::Reached, seq));
    }
    let quoted = match icmp {
        [kind, 0, _, _, _, _, _, _, quoted @ ..] if *kind == time_exceeded => quoted,
        _ => return None,
    };
    // The quoted request must be an ICMP message to our destination.
    let (request, icmp_to_dest) = match dest {
        IpAddr::V4(addr) => (
            skip_ipv4_header(quoted)?,
            *quoted.get(9)? == 1 && quoted.get(16..20)? == addr.octets(),
        ),
        IpAddr::V6(addr) => (
            quoted.get(40..)?,
            *quoted.get(6)? == 58 && quoted.get(24..40)? == addr.octets(),
        ),
    };
    ours(request, echo_request)
        .filter(|_| icmp_to_dest)
        .map(|seq| (Reply::Hop, seq))
}

fn skip_ipv4_header(packet: &[u8]) -> Option<&[u8]> {
    let header_len = usize::from(packet.first()? & 0x0f) * 4;
    if header_len < 20 {
        return None;
    }
    packet.get(header_len..)
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: u16 = 0x1234;
    const SEQ: u16 = 7;
    const DEST4: [u8; 4] = [203, 0, 113, 5];
    const DEST6: [u8; 16] = [0x20, 0x01, 0x0d, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 5];

    /// IPv4 packet carrying `icmp`; `proto` and `dst` matter in quoted headers.
    fn ipv4_to(header_len: usize, proto: u8, dst: [u8; 4], icmp: &[u8]) -> Vec<u8> {
        let mut packet = vec![0u8; header_len];
        packet[0] = 0x40 | (header_len / 4) as u8;
        packet[9] = proto;
        packet[16..20].copy_from_slice(&dst);
        packet.extend_from_slice(icmp);
        packet
    }

    fn ipv4(header_len: usize, icmp: &[u8]) -> Vec<u8> {
        ipv4_to(header_len, 1, DEST4, icmp)
    }

    fn ipv6_to(next_header: u8, dst: [u8; 16], icmp: &[u8]) -> Vec<u8> {
        let mut packet = vec![0x60; 40];
        packet[6] = next_header;
        packet[24..40].copy_from_slice(&dst);
        packet.extend_from_slice(icmp);
        packet
    }

    fn icmp(kind: u8, code: u8, quoted: &[u8]) -> Vec<u8> {
        let mut message = vec![kind, code, 0, 0, 0, 0, 0, 0];
        message.extend_from_slice(quoted);
        message
    }

    fn reply(v6: bool, ident: u16, seq: u16) -> Vec<u8> {
        let mut message = echo_request(v6, ident, seq).to_vec();
        message[0] = icmp_types(v6).1;
        message
    }

    #[test]
    fn ipv4_checksum_verifies_to_zero() {
        assert_eq!(checksum(&echo_request(false, ID, SEQ)), 0);
        assert_eq!(checksum(&[0x00, 0x01, 0xf2]), !0xf201);
    }

    #[test]
    fn ipv6_request_leaves_checksum_to_kernel() {
        let packet = echo_request(true, ID, SEQ);
        assert_eq!((packet[0], &packet[2..4]), (128, &[0, 0][..]));
    }

    #[test]
    fn classifies_ipv4_replies() {
        let own = echo_request(false, ID, SEQ);
        let cases = [
            (
                ipv4(20, &reply(false, ID, SEQ)),
                Some((Reply::Reached, SEQ)),
            ),
            (
                ipv4(24, &reply(false, ID, SEQ)),
                Some((Reply::Reached, SEQ)),
            ),
            (
                ipv4(20, &reply(false, ID, SEQ + 1)),
                Some((Reply::Reached, SEQ + 1)),
            ),
            (ipv4(20, &reply(false, ID + 1, SEQ)), None),
            (
                ipv4(20, &icmp(11, 0, &ipv4(20, &own))),
                Some((Reply::Hop, SEQ)),
            ),
            (
                ipv4(20, &icmp(11, 0, &ipv4(28, &own))),
                Some((Reply::Hop, SEQ)),
            ),
            (ipv4(20, &icmp(11, 1, &ipv4(20, &own))), None),
            (ipv4(20, &icmp(11, 0, &ipv4(20, &own[..6]))), None),
            // A quoted request that is not ICMP or went elsewhere is not ours.
            (ipv4(20, &icmp(11, 0, &ipv4_to(20, 17, DEST4, &own))), None),
            (
                ipv4(20, &icmp(11, 0, &ipv4_to(20, 1, [198, 51, 100, 1], &own))),
                None,
            ),
            (ipv4(20, &own), None),
            (
                ipv4(20, &{
                    let mut r = reply(false, ID, SEQ);
                    r[1] = 3;
                    r
                }),
                None,
            ),
            (
                ipv4(20, &icmp(11, 0, &ipv4(20, &reply(false, ID, SEQ)))),
                None,
            ),
            (vec![0x41, 0, 0, 0, 0, 0, 0, 0], None),
            (vec![], None),
        ];
        for (packet, expected) in cases {
            assert_eq!(
                classify(&packet, IpAddr::from(DEST4), ID),
                expected,
                "{packet:?}"
            );
        }
    }

    #[test]
    fn classifies_ipv6_replies() {
        let own = echo_request(true, ID, SEQ);
        let quoted = ipv6_to(58, DEST6, &own);
        let mut elsewhere = DEST6;
        elsewhere[15] = 9;
        let cases = [
            (reply(true, ID, SEQ), Some((Reply::Reached, SEQ))),
            (reply(true, ID + 1, SEQ), None),
            (icmp(3, 0, &quoted), Some((Reply::Hop, SEQ))),
            (icmp(3, 1, &quoted), None),
            (icmp(3, 0, &quoted[..44]), None),
            (icmp(3, 0, &ipv6_to(17, DEST6, &own)), None),
            (icmp(3, 0, &ipv6_to(58, elsewhere, &own)), None),
            (echo_request(true, ID, SEQ).to_vec(), None),
        ];
        for (packet, expected) in cases {
            assert_eq!(
                classify(&packet, IpAddr::from(DEST6), ID),
                expected,
                "{packet:?}"
            );
        }
    }

    #[test]
    fn parses_bounded_positive_arguments() {
        assert_eq!(parse_arg(Some(&"30".into()), 7, 255, "bad"), Ok(30));
        assert_eq!(parse_arg(None, 7, 255, "bad"), Ok(7));
        for bad in ["0", "256", "-1", "abc", ""] {
            assert!(
                parse_arg(Some(&bad.into()), 7, 255, "bad").is_err(),
                "{bad}"
            );
        }
    }

    #[test]
    fn caps_timeout_at_one_minute() {
        assert_eq!(parse_timeout(None), Ok(Duration::from_millis(2000)));
        assert_eq!(
            parse_timeout(Some(&"60000".into())),
            Ok(Duration::from_secs(60))
        );
        for bad in ["60001", "4294967295", "0"] {
            assert!(parse_timeout(Some(&bad.into())).is_err(), "{bad}");
        }
    }

    fn args(list: &[&str]) -> std::vec::IntoIter<String> {
        list.iter().map(|arg| arg.to_string()).collect::<Vec<_>>().into_iter()
    }

    #[test]
    fn check_takes_no_further_arguments() {
        assert_eq!(
            split_args(args(&["--check"]), "usage", 2),
            Err(ExitCode::SUCCESS)
        );
        assert_eq!(
            split_args(args(&["--check", "192.0.2.1"]), "usage", 2),
            Err(ExitCode::from(2))
        );
    }

    #[test]
    fn splits_host_and_bounded_extra_arguments() {
        assert_eq!(
            split_args(args(&["192.0.2.1", "500"]), "usage", 1),
            Ok(("192.0.2.1".to_string(), vec!["500".to_string()]))
        );
        assert_eq!(split_args(args(&[]), "usage", 1), Err(ExitCode::from(2)));
        assert_eq!(
            split_args(args(&["192.0.2.1", "500", "3"]), "usage", 1),
            Err(ExitCode::from(2))
        );
    }

    #[test]
    fn unprivileged_drop_keeps_working() {
        if let Err(err) = RawSockets::open_and_drop_privileges() {
            assert!(err.starts_with("socket:"), "{err}");
        }
    }

    #[test]
    fn resolves_ip_literals_without_dns() {
        assert_eq!(
            resolve("192.0.2.1").unwrap()[0].ip().to_string(),
            "192.0.2.1"
        );
        assert_eq!(
            resolve("2001:db8::1").unwrap()[0].ip().to_string(),
            "2001:db8::1"
        );
    }
}

//! docsight-traceroute-helper: setuid ICMP traceroute for DOCSight.
//!
//! Usage: docsight-traceroute-helper [--check] <host> [max_hops] [timeout_ms] [probes]
//!
//! Sends `probes` (1-3, default 3) Echo Requests for every hop limit at once
//! and waits one `timeout_ms` for all replies, so a trace takes about one
//! timeout however many hops stay silent.
//!
//! Output: one line per request, grouped by hop (tab-separated):
//! hop_index, replying address, latency_ms. A request without reply prints
//! `hop_index\t*\t-1`. Addresses may differ between requests of one hop
//! (load-balanced paths). Hops behind the target are not printed.
//! Exit: 0 = target reached, 1 = max hops exceeded, 2 = error.
//! Traces the first resolved address that a raw socket of its family can
//! send to, as the ICMP probe would.

use docsight_network_helpers::{
    Reply, fail, format_ms, next_reply, parse_arg, parse_timeout, resolve, send_echo, start,
};
use socket2::Socket;
use std::io;
use std::net::{IpAddr, SocketAddr};
use std::process::ExitCode;
use std::time::{Duration, Instant};

/// Reply to one request: kind, replying address, round-trip time.
type Answer = Option<(Reply, IpAddr, Duration)>;

fn main() -> ExitCode {
    run().unwrap_or_else(|code| code)
}

fn run() -> Result<ExitCode, ExitCode> {
    let usage =
        "usage: docsight-traceroute-helper [--check] <host> [max_hops] [timeout_ms] [probes]";
    let (sockets, host, extra) = start(usage, 3)?;
    let max_hops = parse_arg(extra.first(), 30, 255, "invalid max_hops (1-255)")? as usize;
    let timeout = parse_timeout(extra.get(1))?;
    let probes = parse_arg(extra.get(2), 3, 3, "invalid probes (1-3)")? as usize;
    for dest in resolve(&host)? {
        let Some(sock) = sockets.for_addr(&dest) else {
            continue;
        };
        match trace(sock, &dest, max_hops, probes, timeout) {
            Ok(answers) => {
                let (lines, reached) = report(&answers, max_hops);
                lines.iter().for_each(|line| println!("{line}"));
                return Ok(ExitCode::from(if reached { 0 } else { 1 }));
            }
            Err(err) => eprintln!("sendto {}: {err}", dest.ip()),
        }
    }
    Err(fail("no usable address"))
}

/// Request `i` goes to hop `i % max_hops + 1`; its sequence number is `i`.
fn hop_of(i: usize, max_hops: usize) -> usize {
    i % max_hops + 1
}

/// Send every request, then collect replies until all hops up to the target
/// answered or the timeout after the last request passed.
fn trace(
    sock: &Socket,
    dest: &SocketAddr,
    max_hops: usize,
    probes: usize,
    timeout: Duration,
) -> io::Result<Vec<Answer>> {
    let ident = std::process::id() as u16;
    let mut sent = Vec::with_capacity(max_hops * probes);
    for i in 0..max_hops * probes {
        let hop = hop_of(i, max_hops) as u32;
        match dest {
            SocketAddr::V4(_) => sock.set_ttl_v4(hop)?,
            SocketAddr::V6(_) => sock.set_unicast_hops_v6(hop)?,
        }
        sent.push(Instant::now());
        send_echo(sock, dest, ident, i as u16)?;
    }
    let mut answers: Vec<Answer> = vec![None; sent.len()];
    let deadline = Instant::now() + timeout;
    while let Some((reply, seq, from)) = next_reply(sock, dest, ident, deadline) {
        if let Some(slot @ None) = answers.get_mut(usize::from(seq)) {
            *slot = Some((reply, from, sent[usize::from(seq)].elapsed()));
        }
        let (last, reached) = last_hop(&answers, max_hops);
        let complete =
            (0..answers.len()).all(|i| hop_of(i, max_hops) > last || answers[i].is_some());
        if reached && complete {
            break;
        }
    }
    Ok(answers)
}

/// The last hop to report and whether it is the target: the first hop the
/// target answered from, else `max_hops`.
fn last_hop(answers: &[Answer], max_hops: usize) -> (usize, bool) {
    let target = (0..answers.len())
        .filter(|&i| matches!(answers[i], Some((Reply::Reached, ..))))
        .map(|i| hop_of(i, max_hops))
        .min();
    (target.unwrap_or(max_hops), target.is_some())
}

/// Output lines, hop by hop in request order, and whether the target answered.
fn report(answers: &[Answer], max_hops: usize) -> (Vec<String>, bool) {
    let (last, reached) = last_hop(answers, max_hops);
    let probes = answers.len() / max_hops;
    let lines = (1..=last)
        .flat_map(|hop| (0..probes).map(move |p| (hop, answers[p * max_hops + hop - 1])))
        .map(|(hop, answer)| match answer {
            Some((_, ip, rtt)) => format!("{hop}\t{ip}\t{}", format_ms(rtt)),
            None => format!("{hop}\t*\t-1"),
        })
        .collect();
    (lines, reached)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn answer(reply: Reply, ip: &str, ms: u64) -> Answer {
        Some((reply, ip.parse().unwrap(), Duration::from_millis(ms)))
    }

    #[test]
    fn reports_every_request_up_to_the_target() {
        // Two requests per hop, max 4 hops: index = probe * 4 + hop - 1.
        let mut answers = vec![None; 8];
        answers[0] = answer(Reply::Hop, "192.0.2.1", 1);
        answers[4] = answer(Reply::Hop, "192.0.2.1", 2);
        answers[5] = answer(Reply::Hop, "198.51.100.7", 9);
        answers[2] = answer(Reply::Reached, "203.0.113.5", 12);
        answers[3] = answer(Reply::Reached, "203.0.113.5", 13);
        let (lines, reached) = report(&answers, 4);
        assert!(reached);
        assert_eq!(
            lines,
            [
                "1\t192.0.2.1\t1.00",
                "1\t192.0.2.1\t2.00",
                "2\t*\t-1",
                "2\t198.51.100.7\t9.00",
                "3\t203.0.113.5\t12.00",
                "3\t*\t-1",
            ]
        );
    }

    #[test]
    fn reports_all_hops_when_the_target_stays_silent() {
        let mut answers = vec![None; 3];
        answers[0] = answer(Reply::Hop, "2001:db8::1", 1);
        let (lines, reached) = report(&answers, 3);
        assert!(!reached);
        assert_eq!(lines, ["1\t2001:db8::1\t1.00", "2\t*\t-1", "3\t*\t-1"]);
    }

    #[test]
    fn maps_requests_to_hops_round_by_round() {
        assert_eq!(
            (0..6).map(|i| hop_of(i, 3)).collect::<Vec<_>>(),
            [1, 2, 3, 1, 2, 3]
        );
    }
}

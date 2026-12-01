//! docsight-traceroute-helper: setuid ICMP traceroute for DOCSight.
//!
//! Usage: docsight-traceroute-helper [--check] <host> [max_hops] [timeout_ms] [probes]
//!
//! Sends `probes` (1-3, default 3) Echo Requests per hop limit, hop by hop
//! with a short gap, and reads replies in between, so silent hops cost no
//! extra time: a trace takes about hops x gap plus one `timeout_ms`.
//! No request goes beyond a hop the target already answered from.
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
use std::hash::{BuildHasher, RandomState};
use std::net::{IpAddr, SocketAddr};
use std::process::ExitCode;
use std::time::{Duration, Instant};

/// Reply to one request: kind, replying address, round-trip time.
type Answer = Option<(Reply, IpAddr, Duration)>;

/// Gap between two requests: routers answer a slow stream promptly, and
/// replies are read, and timed, while later requests are still due.
const PACING: Duration = Duration::from_millis(10);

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
            Err(err) => eprintln!("{}: {err}", dest.ip()),
        }
    }
    Err(fail("no usable address"))
}

/// Request `i` goes to hop `i % max_hops + 1`; its sequence number is `i`.
fn hop_of(i: usize, max_hops: usize) -> usize {
    i % max_hops + 1
}

/// Send the requests hop by hop, then wait for the rest of the replies until
/// all hops up to the target answered or `timeout` after the last request.
fn trace(
    sock: &Socket,
    dest: &SocketAddr,
    max_hops: usize,
    probes: usize,
    timeout: Duration,
) -> Result<Vec<Answer>, String> {
    // A fresh identifier per attempt keeps replies to earlier runs or other
    // addresses out of this one.
    let ident = RandomState::new().hash_one(Instant::now()) as u16;
    let mut sent = vec![None; max_hops * probes];
    let mut answers: Vec<Answer> = vec![None; sent.len()];
    let mut last_sent = Instant::now();
    let requests =
        (1..=max_hops).flat_map(|hop| (0..probes).map(move |p| (hop, p * max_hops + hop - 1)));
    for (hop, i) in requests {
        let (target, reached) = last_hop(&answers, max_hops);
        if reached && hop > target {
            break;
        }
        match dest {
            SocketAddr::V4(_) => sock.set_ttl_v4(hop as u32),
            SocketAddr::V6(_) => sock.set_unicast_hops_v6(hop as u32),
        }
        .map_err(|err| format!("set hop limit: {err}"))?;
        sent[i] = Some(Instant::now());
        send_echo(sock, dest, ident, i as u16).map_err(|err| format!("sendto: {err}"))?;
        last_sent = Instant::now();
        collect(
            sock,
            dest,
            ident,
            (&sent, &mut answers),
            max_hops,
            last_sent + PACING,
        );
    }
    if !complete(&answers, max_hops) {
        collect(
            sock,
            dest,
            ident,
            (&sent, &mut answers),
            max_hops,
            last_sent + timeout,
        );
    }
    Ok(answers)
}

/// Record replies until `deadline` or until the trace is complete.
fn collect(
    sock: &Socket,
    dest: &SocketAddr,
    ident: u16,
    (sent, answers): (&[Option<Instant>], &mut [Answer]),
    max_hops: usize,
    deadline: Instant,
) {
    while let Some((reply, seq, from)) = next_reply(sock, dest, ident, deadline) {
        record(answers, sent, seq, reply, from);
        if complete(answers, max_hops) {
            break;
        }
    }
}

/// Store the first reply to a request that was sent; others are dropped.
fn record(answers: &mut [Answer], sent: &[Option<Instant>], seq: u16, reply: Reply, from: IpAddr) {
    let i = usize::from(seq);
    if let (Some(slot @ None), Some(Some(at))) = (answers.get_mut(i), sent.get(i)) {
        *slot = Some((reply, from, at.elapsed()));
    }
}

/// Every request up to the target's hop has its reply; without the target,
/// every request has one. Requests not sent yet count as open.
fn complete(answers: &[Answer], max_hops: usize) -> bool {
    let (last, reached) = last_hop(answers, max_hops);
    (0..answers.len()).all(|i| answers[i].is_some() || (reached && hop_of(i, max_hops) > last))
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
    fn records_only_the_first_reply_to_a_sent_request() {
        let sent = [Some(Instant::now()), None];
        let mut answers = vec![None; 2];
        let ip = "192.0.2.1".parse().unwrap();
        record(&mut answers, &sent, 0, Reply::Hop, ip);
        let first = answers[0];
        // A duplicate, a request never sent and an unknown sequence number change nothing.
        record(&mut answers, &sent, 0, Reply::Reached, ip);
        record(&mut answers, &sent, 1, Reply::Hop, ip);
        record(&mut answers, &sent, 7, Reply::Hop, ip);
        assert_eq!(answers, [first, None]);
        assert!(matches!(first, Some((Reply::Hop, _, _))));
    }

    #[test]
    fn completes_only_when_every_request_up_to_the_target_answered() {
        // Two requests per hop, max 3 hops: index = probe * 3 + hop - 1.
        let mut answers = vec![None; 6];
        answers[0] = answer(Reply::Hop, "192.0.2.1", 1);
        answers[3] = answer(Reply::Hop, "192.0.2.1", 1);
        answers[1] = answer(Reply::Reached, "203.0.113.5", 9);
        // The second request to the target's hop is still open (or not even sent).
        assert!(!complete(&answers, 3));
        answers[4] = answer(Reply::Reached, "203.0.113.5", 9);
        assert!(complete(&answers, 3));
        // Without the target, every request needs a reply.
        let mut silent = vec![answer(Reply::Hop, "192.0.2.1", 1); 6];
        silent[5] = None;
        assert!(!complete(&silent, 3));
        silent[5] = answer(Reply::Hop, "192.0.2.3", 3);
        assert!(complete(&silent, 3));
    }

    #[test]
    fn requests_per_hop_are_bounded() {
        for (value, ok) in [("1", true), ("3", true), ("0", false), ("4", false)] {
            assert_eq!(
                parse_arg(Some(&value.into()), 3, 3, "bad").is_ok(),
                ok,
                "{value}"
            );
        }
    }

    #[test]
    fn maps_requests_to_hops_round_by_round() {
        assert_eq!(
            (0..6).map(|i| hop_of(i, 3)).collect::<Vec<_>>(),
            [1, 2, 3, 1, 2, 3]
        );
    }
}

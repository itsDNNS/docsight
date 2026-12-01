//! docsight-traceroute-helper: setuid ICMP traceroute for DOCSight.
//!
//! Usage: docsight-traceroute-helper [--check] <host> [max_hops] [timeout_ms]
//!
//! Output per hop (tab-separated): hop_index, hop_ip, latency_ms, probes_responded.
//! Silent hops print `hop_index\t*\t-1\t0`. hop_ip is IPv4 or IPv6 text.
//! Exit: 0 = target reached, 1 = max hops exceeded, 2 = error.
//! Traces the first resolved address, as TCP or UDP would for the same name.

use docsight_network_helpers::{
    Reply, fail, format_ms, parse_arg, parse_timeout, probe, resolve, start,
};
use std::net::SocketAddr;
use std::process::ExitCode;
use std::time::{Duration, Instant};

const PROBES_PER_HOP: usize = 3;

fn main() -> ExitCode {
    run().unwrap_or_else(|code| code)
}

fn run() -> Result<ExitCode, ExitCode> {
    let usage = "usage: docsight-traceroute-helper [--check] <host> [max_hops] [timeout_ms]";
    let (sockets, host, extra) = start(usage, 2)?;
    let max_hops = parse_arg(extra.first(), 30, 255, "invalid max_hops (1-255)")?;
    let timeout = parse_timeout(extra.get(1))?;
    let Some(&dest) = resolve(&host)?.first() else {
        return Err(fail("no usable address"));
    };
    let Some(sock) = sockets.for_addr(&dest) else {
        let family = if dest.is_ipv6() { "IPv6" } else { "IPv4" };
        return Err(fail(format_args!("no {family} raw socket available")));
    };

    let ident = std::process::id() as u16;
    let mut seq: u16 = 0;
    for hop in 1..=max_hops as u32 {
        let hop_limit = match dest {
            SocketAddr::V4(_) => sock.set_ttl_v4(hop),
            SocketAddr::V6(_) => sock.set_unicast_hops_v6(hop),
        };
        let probes = if hop_limit.is_ok() { PROBES_PER_HOP } else { 0 };
        let (mut hop_ip, mut best, mut responded, mut reached) = (None, None, 0, false);
        for _ in 0..probes {
            seq = seq.wrapping_add(1);
            if let Ok(Some((reply, from, rtt))) =
                probe(sock, &dest, ident, seq, Instant::now() + timeout)
            {
                responded += 1;
                hop_ip.get_or_insert(from);
                best = Some(best.map_or(rtt, |b: Duration| b.min(rtt)));
                reached |= reply == Reply::Reached;
            }
        }
        match (hop_ip, best) {
            (Some(ip), Some(rtt)) => println!("{hop}\t{ip}\t{}\t{responded}", format_ms(rtt)),
            _ => println!("{hop}\t*\t-1\t0"),
        }
        if reached {
            return Ok(ExitCode::SUCCESS);
        }
    }
    Ok(ExitCode::from(1))
}

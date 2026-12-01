//! docsight-icmp-helper: setuid ICMP echo probe for DOCSight.
//!
//! Usage: docsight-icmp-helper [--check] <host> [timeout_ms]
//! Prints the round-trip time in ms (exit 0) or TIMEOUT (exit 1); exit 2 on error.
//! Tries every resolved address within the overall timeout, like the TCP probe.

use docsight_network_helpers::{Reply, fail, format_ms, parse_timeout, probe, resolve, start};
use std::process::ExitCode;
use std::time::{Duration, Instant};

fn main() -> ExitCode {
    run().unwrap_or_else(|code| code)
}

fn run() -> Result<ExitCode, ExitCode> {
    let (sockets, host, extra) = start(
        "usage: docsight-icmp-helper [--check] <host> [timeout_ms]",
        1,
    )?;
    let total = parse_timeout(extra.first())?;
    // Only addresses with an open socket share the time budget.
    let addrs = resolve(&host)?;
    let targets: Vec<_> = addrs
        .iter()
        .filter_map(|addr| Some((addr, sockets.for_addr(addr)?)))
        .collect();
    if targets.is_empty() {
        return Err(fail("no usable address"));
    }

    let start = Instant::now();
    let ident = std::process::id() as u16;
    let mut any_sent = false;
    for (index, (addr, sock)) in targets.iter().enumerate() {
        let remaining = total.saturating_sub(start.elapsed());
        if remaining.is_zero() {
            break;
        }
        let deadline = Instant::now() + per_address_budget(remaining, targets.len() - index);
        match probe(sock, addr, ident, index as u16 + 1, deadline) {
            Ok(Some((Reply::Reached, _, rtt))) => {
                println!("{}", format_ms(rtt));
                return Ok(ExitCode::SUCCESS);
            }
            Ok(_) => any_sent = true,
            Err(err) => eprintln!("sendto: {err}"),
        }
    }
    if !any_sent {
        return Ok(ExitCode::from(2));
    }
    println!("TIMEOUT");
    Ok(ExitCode::from(1))
}

/// Split the remaining time evenly so a silent first address cannot starve
/// later addresses of their wait.
fn per_address_budget(remaining: Duration, addresses_left: usize) -> Duration {
    remaining / addresses_left as u32
}

#[test]
fn every_address_gets_a_bounded_share() {
    for (total_ms, count) in [(2000, 2), (3000, 3), (2000, 4)] {
        let total = Duration::from_millis(total_ms);
        let mut spent = Duration::ZERO;
        for left in (1..=count).rev() {
            let budget = per_address_budget(total - spent, left);
            assert!(
                !budget.is_zero() && budget < total,
                "{budget:?} of {total:?}"
            );
            spent += budget;
        }
        assert!(spent <= total);
    }
}

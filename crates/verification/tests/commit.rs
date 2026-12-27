//! Bounded single-leader, one-key fixture. Each write uses a unique byte as its commit ID.

use porcupine_rs::{Model, Operation, check_operations};
use rand::{RngExt, SeedableRng, rngs::SmallRng, seq::SliceRandom};
use std::collections::BTreeSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Outcome {
    Ack,
    Failed,
    Unknown,
}

#[derive(Clone, Debug)]
enum Op {
    Write(u8, Outcome),
    Read(Option<u8>),
}

#[derive(Clone, Debug)]
struct Register;
type Entry = Operation<Register>;

impl Model for Register {
    type State = BTreeSet<Option<u8>>;
    type Op = Op;
    type Metadata = ();

    fn init() -> Self::State {
        BTreeSet::from([None])
    }

    fn step(state: &Self::State, op: &Op) -> (bool, Self::State) {
        match *op {
            Op::Write(_, Outcome::Failed) => (true, state.clone()),
            // A timeout closes this interval only once the request has stopped.
            // Keep both possible states until a read disambiguates them.
            Op::Write(v, Outcome::Unknown) => {
                let mut possible = state.clone();
                possible.insert(Some(v));
                (true, possible)
            }
            Op::Write(v, Outcome::Ack) => (true, BTreeSet::from([Some(v)])),
            Op::Read(v) => (state.contains(&v), BTreeSet::from([v])),
        }
    }
}

fn entry(call_time: i64, return_time: i64, op: Op) -> Entry {
    Entry {
        client_id: Some(if matches!(op, Op::Read(_)) { 1 } else { 0 }),
        call_time,
        return_time,
        op,
        metadata: None,
    }
}

#[test]
fn reject_invalid_histories() {
    use Op::{Read, Write};
    use Outcome::*;
    let ack = entry(1, 4, Write(1, Ack));
    let stale = entry(5, 6, Read(None));
    assert!(check_operations(&[ack.clone(), entry(2, 3, Read(None))]));
    assert!(!check_operations(&[ack, stale.clone()]));

    let observed = entry(5, 6, Read(Some(1)));
    assert!(!check_operations(&[
        entry(1, 4, Write(1, Failed)),
        observed.clone()
    ]));
    let lost = entry(1, 4, Write(1, Unknown));
    assert!(check_operations(&[lost.clone(), stale]));
    assert!(check_operations(&[lost.clone(), observed.clone()]));
    assert!(!check_operations(&[
        lost,
        observed,
        entry(7, 8, Read(None))
    ]));
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Fault {
    DiskError,
    LostReply,
    CrashAfterAck,
}

#[derive(Debug, Default)]
struct Replica {
    log: Vec<u8>,
    synced: usize,
    published: Vec<u8>,
}

impl Replica {
    // The previous process's published state cannot survive the crash.
    fn recover(mut log: Vec<u8>, synced: usize) -> Self {
        log.truncate(synced);
        Self {
            published: log.clone(),
            log,
            synced,
        }
    }

    fn matches_prefix(&self, expected: &[u8]) -> bool {
        self.log.get(..self.synced) == Some(expected) && self.published == expected
    }
}

#[test]
fn reject_invalid_recovery() {
    let expected = [1, 2, 3];
    for log in [vec![2, 3], vec![2, 1, 3], vec![1, 2, 3, 4]] {
        let synced = log.len();
        let replica = Replica::recover(log, synced);
        assert!(!replica.matches_prefix(&expected));
    }
    let mut early_ack = Replica {
        log: expected.to_vec(),
        synced: 2,
        published: expected.to_vec(),
    };
    assert!(!early_ack.matches_prefix(&expected));
    early_ack.synced = 3;
    early_ack.published.pop();
    assert!(!early_ack.matches_prefix(&expected));
}

#[derive(Default)]
struct Simulation {
    replica: Replica,
    history: Vec<Entry>,
    clock: i64,
}

impl Simulation {
    fn read(&mut self) {
        let value = self.replica.published.last().copied();
        self.history
            .push(entry(self.clock, self.clock + 1, Op::Read(value)));
        self.clock += 2;
    }

    fn write(&mut self, value: u8, fault: Fault, read_at: u8) {
        let start = self.clock;
        self.clock += 1;
        // Suspend the writer at a seeded boundary to run another client's read.
        for phase in 0..=3 {
            if phase == read_at {
                self.read();
            }
            match phase {
                0 => self.replica.log.push(value),
                1 if fault != Fault::DiskError => self.replica.synced = self.replica.log.len(),
                2 if fault != Fault::DiskError => self.replica.published.push(value),
                _ => (),
            }
            self.clock += 1;
        }
        let outcome = match fault {
            Fault::DiskError => Outcome::Failed,
            Fault::LostReply => Outcome::Unknown,
            Fault::CrashAfterAck => Outcome::Ack,
        };
        self.history
            .push(entry(start, self.clock, Op::Write(value, outcome)));
        self.clock += 1;
    }
}

#[test]
fn simulate_commit_faults() {
    use Fault::*;
    let replay = std::env::var_os("ZEROLITH_SEED").map(|s| {
        s.to_str()
            .unwrap()
            .parse::<u64>()
            .expect("expected a decimal ZEROLITH_SEED")
    });
    let seeds = replay.map_or(0..=63, |seed| seed..=seed);
    for seed in seeds {
        let mut rng = SmallRng::seed_from_u64(seed);
        let mut faults = [DiskError, LostReply, CrashAfterAck, CrashAfterAck];
        faults.shuffle(&mut rng);
        let mut sim = Simulation::default();
        let mut expected = Vec::new();
        for (value, fault) in (1..).zip(faults) {
            sim.write(value, fault, rng.random_range(0..=3));
            // Only this storage oracle knows which unknown outcomes actually committed.
            if fault != DiskError {
                expected.push(value);
            }
            if fault == CrashAfterAck {
                assert!(
                    sim.replica.matches_prefix(&expected),
                    "early ack: ZEROLITH_SEED={seed} {faults:?}, expected {expected:?}, got {:?}",
                    sim.replica
                );
            }
            sim.replica = Replica::recover(sim.replica.log, sim.replica.synced);
            assert!(
                sim.replica.matches_prefix(&expected),
                "bad recovery: ZEROLITH_SEED={seed} {faults:?}, expected {expected:?}, got {:?}",
                sim.replica
            );
            sim.read();
        }
        if replay.is_some() {
            println!("ZEROLITH_SEED={seed} {faults:?} {:?}", sim.history);
        }
        assert!(
            check_operations(&sim.history),
            "ZEROLITH_SEED={seed} {faults:?} {:?}",
            sim.history
        );
    }
}

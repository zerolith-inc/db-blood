---------------------- MODULE BranchProtection ----------------------
EXTENDS Naturals, TLC

\* One durable work identity. Arbitrary commit order, including repeated
\* changes and a deadline crossing before the expiry worker runs.
VARIABLES live, guarded, ttl
vars == <<live, guarded, ttl>>
Init == /\ live = TRUE /\ guarded = FALSE /\ ttl = "none"
Active == live /\ ttl # "due"
Protect == /\ Active /\ ttl = "none" /\ guarded' = TRUE
           /\ UNCHANGED <<live, ttl>>
Unprotect == /\ Active /\ guarded' = FALSE /\ UNCHANGED <<live, ttl>>
Patch == /\ Active /\ ~guarded /\ ttl' \in {"none", "future"}
         /\ UNCHANGED <<live, guarded>>
Tick == /\ live /\ ttl = "future" /\ ttl' = "due"
        /\ UNCHANGED <<live, guarded>>
Drop == /\ live /\ ~guarded /\ live' = FALSE /\ UNCHANGED <<guarded, ttl>>
Expire == /\ live /\ ttl = "due" /\ live' = FALSE /\ UNCHANGED <<guarded, ttl>>
Next == Protect \/ Unprotect \/ Patch \/ Tick \/ Drop \/ Expire \/ UNCHANGED vars
Exclusive == guarded => (live /\ ttl = "none")
=====================================================================

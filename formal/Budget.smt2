; Unsigned 64-bit counters. Each wrapped arithmetic operation is explicit.
(set-logic QF_LIA)
(define-fun modulus () Int 18446744073709551616)
(define-fun u64 ((x Int)) Bool (and (<= 0 x) (< x modulus)))
(declare-const cap Int)
(declare-const used Int)
(declare-const held Int)
(declare-const extra Int)
(assert (and (u64 cap) (u64 used) (u64 held) (u64 extra)))
(define-fun fits () Bool (<= (+ used held extra) cap))
(define-fun remainder () Int (mod (- cap used) modulus))
(define-fun guarded () Bool
  (and (<= used cap) (<= held remainder)
       (<= extra (mod (- remainder held) modulus))))
; The naive wrapping addition must admit an overrun from a valid state.
(push)
(assert (<= (+ used held) cap))
(assert (<= (mod (+ used held extra) modulus) cap))
(assert (not fits))
(check-sat)
(pop)
; Neither false admission nor refusal is allowed, including equality.
(assert (distinct guarded fits))
(check-sat)

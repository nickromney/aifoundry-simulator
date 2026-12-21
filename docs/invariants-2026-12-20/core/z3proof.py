from z3 import *

# Real-arithmetic model of RateLimiter.admit's request side (app/rate_limits.py:143-195), SLACK = 1e-6.
owed, dt, interval, limit, SL = Reals("owed dt interval limit SL")
decayed = If(owed - dt / interval > 0, owed - dt / interval, 0)
admits = limit - decayed > SL  # _whole(limit - owed) >= 1  <=>  limit - owed - SL > 0
nxt = If(admits, decayed + 1, decayed)
Inv = lambda o: And(o >= 0, o < limit + 1)
pre = And(SL == Q(1, 10**6), interval > 0, limit >= 1, dt >= 0)


def prove(name, claim):
    s = Solver()
    s.add(pre, Not(claim))
    r = s.check()
    print(f"{name}: {'PROVED (unsat negation)' if r == unsat else 'REFUTED ' + str(s.model())}")


prove("init: owed=0 satisfies Inv", Inv(RealVal(0)))
prove("step: Inv(owed) => Inv(owed') for every dt, limit, interval", Implies(Inv(owed), Inv(nxt)))
prove(
    "header: Inv(owed') => floor(limit-owed'+1/2) >= -1, i.e. limit-owed'+1/2 >= -1",
    Implies(Inv(owed), limit - nxt + Q(1, 2) >= -1),
)
prove(
    "header: remaining <= limit, i.e. limit-owed'+1/2 < limit+1", Implies(Inv(owed), limit - nxt + Q(1, 2) < limit + 1)
)
# tokens: used' = used + t when admitted (left >= max(1,t)), window reset sets used=0
used, t, tpm = Ints("used t tpm")
left = tpm - used
adm = left >= If(t > 1, t, 1)
used2 = If(adm, used + If(t > 0, t, 0), used)
s = Solver()
s.add(tpm >= 1, used >= 0, used <= tpm, Not(And(used2 >= 0, used2 <= tpm)))
print("tokens: 0<=used<=TPM is inductive:", "PROVED" if s.check() == unsat else s.model())
# Retry-After liveness over the reals: refused by requests, wait R = max(1, ceil(owed*interval - window - SL)), window = limit*interval
R = Real("R")
k = Int("k")
x = owed * interval - limit * interval
s = Solver()
s.add(
    pre,
    Inv(owed),
    Not(limit - owed > SL),
    k == R,
    Or(And(x - SL <= 1, R == 1), And(x - SL > 1, R >= x - SL, R < x - SL + 1)),
    Not(limit - (owed - R / interval) > SL),
)
print("Retry-After always enough:", "PROVED" if s.check() == unsat else f"REFUTED, e.g. {s.model()}")

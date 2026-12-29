/*
 * _fast_kernels.c — Pure C99 numerical kernels loaded via Python ctypes.
 *
 * Zero Python/NumPy C-API headers required: compiles cleanly with any standard
 * C99 compiler (`cc -O3 -shared -fPIC`) on both macOS and Linux. Do NOT pass
 * -ffast-math so IEEE-754 NaN handling and drawdown eps boundaries stay exact.
 *
 * Kernels:
 *   1. compute_returns_with_stop_c — bar-by-bar ATR stop replay (pipeline_utils)
 *   2. mc_guarded_batch_c / mc_guarded_replay_step_c — prop_guarded_mc
 *   3. mc_realsim_batch_c — prop_realsim_mc
 */

#include <math.h>
#include <stdint.h>
#include <stddef.h>

/* --------------------------------------------------------------------------
 * Deterministic PRNG: splitmix64 seeding + xoshiro256**
 * -------------------------------------------------------------------------- */

typedef struct {
    uint64_t s[4];
} rng_t;

static inline uint64_t splitmix64(uint64_t *x) {
    uint64_t z = (*x += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static inline void rng_seed(rng_t *r, uint64_t seed) {
    uint64_t x = seed;
    r->s[0] = splitmix64(&x);
    r->s[1] = splitmix64(&x);
    r->s[2] = splitmix64(&x);
    r->s[3] = splitmix64(&x);
}

static inline uint64_t rotl64(const uint64_t x, int k) {
    return (x << k) | (x >> (64 - k));
}

static inline uint64_t rng_u64(rng_t *r) {
    const uint64_t result = rotl64(r->s[1] * 5ULL, 7) * 9ULL;
    const uint64_t t = r->s[1] << 17;
    r->s[2] ^= r->s[0];
    r->s[3] ^= r->s[1];
    r->s[1] ^= r->s[2];
    r->s[0] ^= r->s[3];
    r->s[2] ^= t;
    r->s[3] = rotl64(r->s[3], 45);
    return result;
}

/* Uniform double in [0, 1) with full 53-bit precision */
static inline double rng_uniform(rng_t *r) {
    return (double)(rng_u64(r) >> 11) * (1.0 / 9007199254740992.0);
}

/* Unbiased uniform integer in [0, bound) */
static inline int64_t rng_bounded(rng_t *r, int64_t bound) {
    if (bound <= 1) return 0;
    uint64_t b = (uint64_t)bound;
    uint64_t threshold = (uint64_t)(-b) % b;
    for (;;) {
        uint64_t x = rng_u64(r);
        if (x >= threshold) {
            return (int64_t)(x % b);
        }
    }
}

/* Geometric(p) on {1, 2, ...} with mean 1/p */
static inline int64_t rng_geometric(rng_t *r, double p) {
    if (p >= 1.0) return 1;
    double u = rng_uniform(r);
    /* Avoid log(0) */
    while (u <= 0.0) {
        u = rng_uniform(r);
    }
    return 1 + (int64_t)floor(log(u) / log(1.0 - p));
}

/* --------------------------------------------------------------------------
 * 1. ATR stop-loss return replay (matches pipeline_utils.compute_returns_with_stop)
 * -------------------------------------------------------------------------- */

void compute_returns_with_stop_c(
    int64_t n,
    const double *s,
    const double *close,
    const double *low,
    const double *high,
    const double *atr,
    double stop_mult,
    double *out,
    double *held
) {
    if (n < 2) return;
    int64_t i = 1;
    while (i < n) {
        double pos = s[i - 1];
        if (pos == 0.0 || isnan(pos)) {
            i++;
            continue;
        }
        double entry = close[i - 1];
        double a = atr[i - 1];
        int has_stop = (a > 0.0); /* False for NaN and <= 0.0 */
        double stop = 0.0;
        if (has_stop) {
            stop = (pos > 0.0) ? (entry - stop_mult * a) : (entry + stop_mult * a);
        }
        int stopped = 0;
        while (i < n && s[i - 1] == pos) {
            if (stopped) {
                i++;
                continue;
            }
            double prev_c = close[i - 1];
            held[i] = pos;
            if (has_stop && ((pos > 0.0 && low[i] <= stop) || (pos < 0.0 && high[i] >= stop))) {
                out[i] = (pos > 0.0) ? ((stop - prev_c) / prev_c) : ((prev_c - stop) / prev_c);
                stopped = 1;
            } else {
                double br = (close[i] - prev_c) / prev_c;
                out[i] = (pos > 0.0) ? br : -br;
            }
            i++;
        }
    }
}

/*
 * Fused ATR stop-loss replay + trading costs + GT-Score in one C pass.
 * Writes net returns (length n-1) into caller-owned scratch buffer `net_out`
 * (zero per-combo heap allocations) and returns exact GT-Score directly.
 * Matches compute_returns_with_stop -> apply_trading_costs -> compute_gt_score.
 */
double eval_stop_net_gt_c(
    int64_t n,
    const double *s,
    const double *close,
    const double *low,
    const double *high,
    const double *atr,
    double stop_mult,
    int spread_is_arr,
    double half_spread_scalar,
    double full_spread_scalar,
    const double *half_spread_arr,  /* len n-1 if spread_is_arr else NULL */
    const double *full_spread_arr,  /* len n-1 if spread_is_arr else NULL */
    int comm_is_arr,
    double comm_scalar,
    const double *comm_arr,         /* len n-1 if comm_is_arr else NULL */
    int in_roll_flat,
    int rt_is_arr,
    double rt_scalar,
    const double *rt_arr,           /* len n-1 if in_roll_flat && rt_is_arr else NULL */
    double daily_swap,
    double short_swap,
    const double *gaps,             /* len n-1 or NULL */
    double sortino_cap,
    double bars_per_year,
    double *net_out                 /* caller-owned buffer len n-1 */
) {
    if (n < 3) return 0.0;
    const int64_t m = n - 1;

    /* Pass 1: ATR stop replay + inline trading costs + running sums for GT-Score */
    int64_t n_valid = 0;
    int64_t n_active = 0;
    int64_t n_pos = 0;
    int64_t n_down = 0;
    double sum_all = 0.0;
    double sum_down = 0.0;
    double single_down = 0.0;

    double prev_held = 0.0; /* held[0] is always 0.0 */
    int64_t i = 1;
    while (i < n) {
        double pos = s[i - 1];
        if (pos == 0.0 || isnan(pos)) {
            int64_t k = i - 1;
            double net = 0.0;
            /* cur_held == 0.0; exit if prev_held != 0.0 */
            if (prev_held != 0.0) {
                net -= spread_is_arr ? half_spread_arr[k] : half_spread_scalar;
            }
            prev_held = 0.0;
            net_out[k] = net;
            if (!isnan(net)) {
                n_valid++;
                sum_all += net;
                if (net != 0.0) {
                    n_active++;
                    if (net > 0.0) n_pos++;
                    else {
                        n_down++;
                        sum_down += net;
                        single_down = net;
                    }
                }
            }
            i++;
            continue;
        }

        double entry = close[i - 1];
        double a = atr[i - 1];
        int has_stop = (a > 0.0);
        double stop = 0.0;
        if (has_stop) {
            stop = (pos > 0.0) ? (entry - stop_mult * a) : (entry + stop_mult * a);
        }
        int stopped = 0;
        while (i < n && s[i - 1] == pos) {
            int64_t k = i - 1;
            double gross = 0.0;
            double cur_held = 0.0;
            if (!stopped) {
                double prev_c = close[i - 1];
                cur_held = pos;
                if (has_stop && ((pos > 0.0 && low[i] <= stop) || (pos < 0.0 && high[i] >= stop))) {
                    gross = (pos > 0.0) ? ((stop - prev_c) / prev_c) : ((prev_c - stop) / prev_c);
                    stopped = 1;
                } else {
                    double br = (close[i] - prev_c) / prev_c;
                    gross = (pos > 0.0) ? br : -br;
                }
            }

            double net = gross;
            if (prev_held == 0.0 && cur_held != 0.0) {
                double hs = spread_is_arr ? half_spread_arr[k] : half_spread_scalar;
                double cm = comm_is_arr ? comm_arr[k] : comm_scalar;
                net -= (hs + cm);
            } else if (prev_held != 0.0 && cur_held == 0.0) {
                net -= spread_is_arr ? half_spread_arr[k] : half_spread_scalar;
            } else if (prev_held != 0.0 && cur_held != 0.0 && cur_held != prev_held) {
                double fs = spread_is_arr ? full_spread_arr[k] : full_spread_scalar;
                double cm = comm_is_arr ? comm_arr[k] : comm_scalar;
                net -= (fs + cm);
            }

            if (cur_held != 0.0) {
                if (in_roll_flat) {
                    net -= rt_is_arr ? rt_arr[k] : rt_scalar;
                } else {
                    double sw = (cur_held < 0.0) ? short_swap : daily_swap;
                    if (gaps != NULL) sw *= gaps[k];
                    net += sw;
                }
            }

            prev_held = cur_held;
            net_out[k] = net;
            if (!isnan(net)) {
                n_valid++;
                sum_all += net;
                if (net != 0.0) {
                    n_active++;
                    if (net > 0.0) n_pos++;
                    else {
                        n_down++;
                        sum_down += net;
                        single_down = net;
                    }
                }
            }
            i++;
        }
    }

    if (n_valid < 2 || n_active < 20) return 0.0;

    /* Pass 2: exact two-pass sample variance (ddof=1 matches pandas/numpy) */
    const double mean_all = sum_all / (double)n_valid;
    const double mean_down = (n_down >= 2) ? (sum_down / (double)n_down) : 0.0;
    double sq_all = 0.0;
    double sq_down = 0.0;
    for (int64_t k = 0; k < m; k++) {
        double x = net_out[k];
        if (isnan(x)) continue;
        double d = x - mean_all;
        sq_all += d * d;
        if (n_down >= 2 && x < 0.0) {
            double dd = x - mean_down;
            sq_down += dd * dd;
        }
    }

    const double ann = (bars_per_year > 0.0) ? bars_per_year : 252.0;
    const double sqrt_ann = sqrt(ann);
    const double annual_ret = mean_all * ann;
    const double annual_vol = sqrt(sq_all / (double)(n_valid - 1)) * sqrt_ann;
    if (annual_vol < 1e-6) return 0.0;

    const double sharpe = annual_ret / annual_vol;
    double downside_dev = 0.0;
    if (n_down >= 2) {
        downside_dev = sqrt(sq_down / (double)(n_down - 1)) * sqrt_ann;
    } else if (n_down == 1) {
        downside_dev = fabs(single_down) * sqrt_ann;
    }

    double sortino = (downside_dev > 1e-8) ? (annual_ret / downside_dev) : sharpe;
    if (sortino > sortino_cap) sortino = sortino_cap;
    else if (sortino < -sortino_cap) sortino = -sortino_cap;

    const double win_rate = (double)n_pos / (double)n_active;
    const double gt = (sharpe + 2.0 * sortino + 2.0 * (win_rate - 0.5)) / 3.0;
    return (gt < 0.0) ? 0.0 : gt;
}

/* --------------------------------------------------------------------------
 * 2. Guarded multi-step prop MC (matches scripts/prop_guarded_mc.py)
 * -------------------------------------------------------------------------- */

typedef struct {
    double equity;
    double peak;
    double max_dd;
    double low;
    double gain;
    double loss;
} acct_t;

static inline void acct_init(acct_t *a) {
    a->equity = 1.0;
    a->peak = 1.0;
    a->max_dd = 0.0;
    a->low = 1.0;
    a->gain = 0.0;
    a->loss = 0.0;
}

static inline void acct_book(acct_t *a, double x) {
    double prev = a->equity;
    a->equity *= (1.0 + x);
    double d = a->equity - prev;
    if (d >= 0.0) {
        a->gain += d;
    } else {
        a->loss -= d;
    }
    if (a->equity > a->peak) a->peak = a->equity;
    double dd = a->equity / a->peak - 1.0;
    if (dd < a->max_dd) a->max_dd = dd;
    if (a->equity < a->low) a->low = a->equity;
}

typedef struct {
    double equity;
    double best;
    int64_t days;
    int64_t flat_left;
} step_state_t;

/*
 * Process one trading day inside a challenge step.
 * Returns: -1 (continue), 0 (pass), 1 (daily DQ), 2 (total DQ), 3 (timeout).
 */
static inline int guarded_step_day(
    step_state_t *st,
    acct_t *acct,
    double x,
    double lo_daily,
    double lo_eq,
    double target,
    double step_total,
    double total_line,
    int total_mode,       /* 0=underwater, 1=static, 2=step */
    int guard_mode,       /* 0=none, 1=perfect, 2=slipped, 3=leaky */
    double halt,
    double slip,
    double caught_at,
    double p_miss,
    int64_t post_halt_flat,
    double daily_lim,
    double consistency,
    int64_t max_days,
    double shock_p,
    double shock_ret,
    double shock_draw,    /* only used when shock_p > 0 */
    double miss_draw      /* only used when guard_mode == 3 */
) {
    const double eps = 1e-9;
    st->days += 1;

    if (st->flat_left > 0) {
        st->flat_left -= 1;
        x = 0.0;
        lo_daily = 0.0;
        lo_eq = 0.0;
    } else if (shock_p > 0.0 && shock_draw < shock_p) {
        x = shock_ret;
        lo_daily = shock_ret;
        lo_eq = shock_ret;
    } else if (guard_mode != 0 && lo_daily <= halt + eps) {
        double base_ratio = 1.0;
        if (lo_daily != lo_eq) {
            double denom = 1.0 + lo_daily;
            if (denom < 1e-9) denom = 1e-9;
            double ratio = (1.0 + lo_eq) / denom;
            base_ratio = (ratio > 1.0) ? ratio : 1.0;
        }
        if (guard_mode == 1) {
            double v = base_ratio * (1.0 + halt) - 1.0;
            x = (v < 0.0) ? v : 0.0;
            double ld = (1.0 + x) / base_ratio - 1.0;
            lo_daily = (ld < halt) ? ld : halt;
            lo_eq = x;
            st->flat_left = post_halt_flat;
        } else if (guard_mode == 2 || miss_draw >= p_miss) {
            double v = base_ratio * (1.0 + caught_at) - 1.0;
            x = (v < -slip) ? v : -slip;
            double ld = (1.0 + x) / base_ratio - 1.0;
            lo_daily = (ld < caught_at) ? ld : caught_at;
            lo_eq = x;
            st->flat_left = post_halt_flat;
        }
    }

    double prev = st->equity;
    double prev_acct_eq = acct->equity;
    double prev_acct_peak = acct->peak;
    st->equity *= (1.0 + x);
    acct_book(acct, x);

    double diff = st->equity - prev;
    if (diff > st->best) st->best = diff;

    if (lo_daily <= daily_lim + eps) {
        return 1; /* daily */
    }
    if (total_mode == 0) {
        double acct_low = prev_acct_eq * (1.0 + lo_eq);
        if (acct->equity < acct_low) acct_low = acct->equity;
        if (acct_low - (1.0 + total_line) * prev_acct_peak <= eps) {
            return 2; /* total */
        }
        if (acct->equity - (1.0 + total_line) * acct->peak <= eps) {
            return 2; /* total */
        }
    } else {
        double eq_low = prev * (1.0 + lo_eq);
        if (st->equity < eq_low) eq_low = st->equity;
        if (eq_low - 1.0 <= step_total + eps) {
            return 2; /* total */
        }
    }
    double bar = st->best / consistency;
    if (target > bar) bar = target;
    if (st->equity - 1.0 >= bar) {
        return 0; /* pass */
    }
    if (st->days >= max_days) {
        return 3; /* timeout */
    }
    return -1;
}

/*
 * Deterministic single-step replay over an explicit index sequence + uniform draws.
 * Used by tests to verify bit-exact parity against Python prop_guarded_mc.run_step.
 */
int mc_guarded_replay_step_c(
    int64_t n_indices,
    const int64_t *indices,
    const double *returns,
    const double *intraday,       /* may be NULL */
    const double *intraday_eq,    /* may be NULL */
    const double *shock_draws,    /* may be NULL */
    const double *miss_draws,     /* may be NULL */
    double target,
    double step_total,
    double total_line,
    int total_mode,
    int guard_mode,
    double halt,
    double slip,
    double p_miss,
    int64_t post_halt_flat,
    double daily_lim,
    double consistency,
    int64_t max_days,
    double shock_p,
    double shock_ret,
    double *acct_io,              /* [equity, peak, max_dd, low, gain, loss] */
    int64_t *days_out
) {
    acct_t acct;
    acct.equity = acct_io[0];
    acct.peak = acct_io[1];
    acct.max_dd = acct_io[2];
    acct.low = acct_io[3];
    acct.gain = acct_io[4];
    acct.loss = acct_io[5];

    step_state_t st = {1.0, 0.0, 0, 0};
    double caught_at = halt - slip;
    int outcome = 3; /* timeout */

    for (int64_t k = 0; k < n_indices && st.days < max_days; k++) {
        int64_t idx = indices[k];
        double x = returns[idx];
        double lo_daily = intraday ? intraday[idx] : x;
        double lo_eq = intraday_eq ? intraday_eq[idx] : lo_daily;
        double sd = shock_draws ? shock_draws[k] : 1.0;
        double md = miss_draws ? miss_draws[k] : 1.0;
        int rc = guarded_step_day(
            &st, &acct, x, lo_daily, lo_eq,
            target, step_total, total_line, total_mode, guard_mode,
            halt, slip, caught_at, p_miss, post_halt_flat,
            daily_lim, consistency, max_days, shock_p, shock_ret, sd, md
        );
        if (rc >= 0) {
            outcome = rc;
            break;
        }
    }

    acct_io[0] = acct.equity;
    acct_io[1] = acct.peak;
    acct_io[2] = acct.max_dd;
    acct_io[3] = acct.low;
    acct_io[4] = acct.gain;
    acct_io[5] = acct.loss;
    *days_out = st.days;
    return outcome;
}

void mc_guarded_batch_c(
    int64_t n_ret,
    const double *returns,
    const double *intraday,       /* may be NULL */
    const double *intraday_eq,    /* may be NULL */
    int64_t n_targets,
    const double *targets,
    int64_t n_paths,
    int64_t block,
    int bootstrap,                /* 0=moving, 1=circular, 2=stationary */
    int total_mode,               /* 0=underwater, 1=static, 2=step */
    int guard_mode,               /* 0=none, 1=perfect, 2=slipped, 3=leaky */
    double halt,
    double slip,
    double p_miss,
    int64_t post_halt_flat,
    double daily_lim,
    double total_line,
    double consistency,
    int64_t max_days,
    double shock_p,
    double shock_mult,
    uint64_t seed,
    int64_t *counts_out,          /* [pass, daily, total, timeout] */
    int64_t *pass_days_out,       /* len n_paths; first counts_out[0] valid */
    double *dds_out,              /* len n_paths */
    double *lows_out,             /* len n_paths */
    double *pfs_out               /* len n_paths (NaN if loss == 0) */
) {
    counts_out[0] = counts_out[1] = counts_out[2] = counts_out[3] = 0;
    if (n_ret <= 0 || n_paths <= 0) return;

    double worst_obs = returns[0];
    for (int64_t i = 1; i < n_ret; i++) {
        if (returns[i] < worst_obs) worst_obs = returns[i];
    }
    if (intraday) {
        for (int64_t i = 0; i < n_ret; i++) {
            if (intraday[i] < worst_obs) worst_obs = intraday[i];
        }
    }
    if (intraday_eq) {
        for (int64_t i = 0; i < n_ret; i++) {
            if (intraday_eq[i] < worst_obs) worst_obs = intraday_eq[i];
        }
    }
    double shock_ret = (worst_obs < 0.0 ? worst_obs : 0.0) * shock_mult;
    if (shock_ret < -0.99) shock_ret = -0.99;

    double caught_at = halt - slip;
    int64_t moving_bound = (n_ret - block + 1 > 1) ? (n_ret - block + 1) : 1;
    double geom_p = 1.0 / (double)(block > 1 ? block : 1);

    rng_t rng;
    rng_seed(&rng, seed);

    int64_t pass_cnt = 0;
    for (int64_t path = 0; path < n_paths; path++) {
        int64_t total_days = 0;
        int alive = 1;
        acct_t acct;
        acct_init(&acct);
        double bal = 1.0;

        for (int64_t ti = 0; ti < n_targets; ti++) {
            double target = targets[ti];
            double step_total = (total_mode == 1) ? ((1.0 + total_line) / bal - 1.0) : total_line;
            step_state_t st = {1.0, 0.0, 0, 0};
            int outcome = 3; /* timeout */

            while (st.days < max_days) {
                int64_t start_idx, blk_len;
                if (bootstrap == 1) {
                    start_idx = rng_bounded(&rng, n_ret);
                    blk_len = block;
                } else if (bootstrap == 2) {
                    blk_len = rng_geometric(&rng, geom_p);
                    start_idx = rng_bounded(&rng, n_ret);
                } else {
                    start_idx = rng_bounded(&rng, moving_bound);
                    int64_t end_idx = start_idx + block;
                    if (end_idx > n_ret) end_idx = n_ret;
                    blk_len = end_idx - start_idx;
                }

                int done = 0;
                for (int64_t k = 0; k < blk_len; k++) {
                    int64_t idx = (bootstrap == 0) ? (start_idx + k) : ((start_idx + k) % n_ret);
                    double x = returns[idx];
                    double lo_daily = intraday ? intraday[idx] : x;
                    double lo_eq = intraday_eq ? intraday_eq[idx] : lo_daily;
                    double sd = (shock_p > 0.0 && st.flat_left == 0) ? rng_uniform(&rng) : 1.0;
                    /* Consume miss_draw only when leaky branch actually reaches the coin flip */
                    double md = 1.0;
                    if (guard_mode == 3 && st.flat_left == 0 && !(shock_p > 0.0 && sd < shock_p)
                            && lo_daily <= halt + 1e-9) {
                        md = rng_uniform(&rng);
                    }
                    int rc = guarded_step_day(
                        &st, &acct, x, lo_daily, lo_eq,
                        target, step_total, total_line, total_mode, guard_mode,
                        halt, slip, caught_at, p_miss, post_halt_flat,
                        daily_lim, consistency, max_days, shock_p, shock_ret, sd, md
                    );
                    if (rc >= 0) {
                        outcome = rc;
                        done = 1;
                        break;
                    }
                }
                if (done) break;
            }

            total_days += st.days;
            if (outcome != 0) {
                counts_out[outcome] += 1;
                alive = 0;
                break;
            }
            bal *= (1.0 + target);
        }

        if (alive) {
            counts_out[0] += 1;
            pass_days_out[pass_cnt++] = total_days;
        }
        dds_out[path] = acct.max_dd;
        lows_out[path] = acct.low - 1.0;
        pfs_out[path] = (acct.loss > 0.0) ? (acct.gain / acct.loss) : NAN;
    }
}

/* --------------------------------------------------------------------------
 * 3. Single-step realsim MC (matches scripts/prop_realsim_mc.py)
 * -------------------------------------------------------------------------- */

void mc_realsim_batch_c(
    int64_t n_ret,
    const double *arr,
    int64_t n_sim,
    int64_t horizon,
    int64_t block,
    double daily_lim,
    double total_lim,
    double profit_target,
    uint64_t seed,
    int64_t *counts_out,          /* [pass, daily, total, timeout] */
    int64_t *pass_days_out,       /* len n_sim; first counts_out[0] valid */
    double *ends_out              /* len n_sim */
) {
    counts_out[0] = counts_out[1] = counts_out[2] = counts_out[3] = 0;
    if (n_ret <= 0 || n_sim <= 0) return;

    int64_t eff_block = (block <= 1) ? 1 : block;
    int64_t start_bound = (eff_block == 1)
        ? n_ret
        : ((n_ret - eff_block + 1 > 1) ? (n_ret - eff_block + 1) : 1);

    rng_t rng;
    rng_seed(&rng, seed);

    int64_t pass_cnt = 0;
    for (int64_t sim = 0; sim < n_sim; sim++) {
        double e = 1.0;
        double peak = 1.0;
        int64_t day = 0;
        int outcome = 3; /* timeout */

        while (day < horizon) {
            int64_t st = rng_bounded(&rng, start_bound);
            int64_t end_idx = st + eff_block;
            if (end_idx > n_ret) end_idx = n_ret;

            int done = 0;
            for (int64_t idx = st; idx < end_idx && day < horizon; idx++) {
                day += 1;
                double r = arr[idx];
                if (r <= daily_lim) {
                    outcome = 1; /* daily */
                    done = 1;
                    break;
                }
                e *= (1.0 + r);
                if (e > peak) peak = e;
                if (e / peak - 1.0 <= total_lim) {
                    outcome = 2; /* total */
                    done = 1;
                    break;
                }
                if (e - 1.0 >= profit_target) {
                    outcome = 0; /* pass */
                    done = 1;
                    break;
                }
            }
            if (done) break;
        }

        counts_out[outcome] += 1;
        if (outcome == 0) {
            pass_days_out[pass_cnt++] = day;
        }
        ends_out[sim] = e - 1.0;
    }
}

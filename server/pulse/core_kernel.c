/* Exit kernel shared by the walk-forward simulator and the live engine (strategy_core.py).
 * A signal is decided on the close of bar i; the position opens at open[i+1].
 * Inside a bar the stop is checked before the target (pessimistic). The trailing stop uses the
 * peak of the bars BEFORE the current one, so a bar never trails on its own high.
 * One position per (lane, symbol): events that fire while it is open are skipped.
 */
#include <math.h>

#define OPEN_END (-1)

int ck_run(const double *o, const double *h, const double *l, const double *c, int n,
           const int *ev_i, const signed char *ev_d, int ne,
           double tp, double sl, double arm, double give, int max_hold,
           int *out_ev, int *out_exit, double *out_ret, signed char *out_why)
{
    int k = 0, busy_until = -1;
    for (int e = 0; e < ne; e++) {
        int i = ev_i[e];
        if (i < busy_until || i + 1 >= n)
            continue;
        int d = ev_d[e];
        double entry = o[i + 1];
        if (!(entry > 0))
            continue;
        double stop = entry * (1.0 - d * sl);
        double target = entry * (1.0 + d * tp);
        double peak = entry;
        int exit_i = OPEN_END;
        double px = entry;
        signed char why = 0; /* 1 sl, 2 tp, 3 trail, 4 time */
        for (int j = i + 1; j < n; j++) {
            double s = stop;
            int trailed = 0;
            if (arm > 0 && d * (peak - entry) / entry >= arm) {
                double t = peak * (1.0 - d * give);
                if (d * (t - s) > 0) {
                    s = t;
                    trailed = 1;
                }
            }
            if (d > 0 ? l[j] <= s : h[j] >= s) {
                /* a gap through the stop fills at the open, not at the stop */
                px = (d > 0 ? o[j] < s : o[j] > s) ? o[j] : s;
                why = trailed ? 3 : 1;
                exit_i = j;
                break;
            }
            if (d > 0 ? h[j] >= target : l[j] <= target) {
                px = target;
                why = 2;
                exit_i = j;
                break;
            }
            if (j - i >= max_hold) {
                px = c[j];
                why = 4;
                exit_i = j;
                break;
            }
            if (d > 0 ? h[j] > peak : l[j] < peak)
                peak = d > 0 ? h[j] : l[j];
        }
        out_ev[k] = e;
        out_exit[k] = exit_i;
        out_ret[k] = exit_i == OPEN_END ? 0.0 : d * (px - entry) / entry;
        out_why[k] = why;
        k++;
        busy_until = exit_i == OPEN_END ? n : exit_i;
    }
    return k;
}

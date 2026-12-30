/* Path search for neaten_routes.py.
 *
 * router.c finds the shortest path.  This one finds the tidiest: the state
 * includes the direction of travel, so a bend can be charged for, and a path
 * may only go straight on or turn by 45 or 90 degrees.
 *
 *   hard   1 where this net's copper may not go            [NL][NY][NX]
 *   extra  added to the cost of each step into a cell      [NL][NY][NX]
 *   vhard  1 where a via may not go                        [NY][NX]
 *   vextra added to the cost of a via                      [NY][NX]
 *   src    (layer, x, y) triples, with a starting cost each in srcc
 *   tgt    0/1 grid of cells that end the search           [NL][NY][NX]
 *   box    bounding box of the targets: x0, y0, x1, y1
 *   grain  per layer: 0 prefers level runs, 1 upright ones, -1 neither
 *   bend   price of a 45-degree turn; corner, of a square one
 *   rush   1 for the cheapest path; more is quicker and less exact
 */
#include <math.h>
#include <stdlib.h>
#include <string.h>

typedef struct { float f; int n; } Item;
static Item *H;
static long hn, hcap;

static void push(float f, int n) {
    if (hn == hcap) {
        hcap = hcap ? 2 * hcap : 1 << 16;
        H = (Item *) realloc(H, hcap * sizeof(Item));
    }
    long i = hn++;
    while (i > 0 && H[(i - 1) / 2].f > f) { H[i] = H[(i - 1) / 2]; i = (i - 1) / 2; }
    H[i].f = f; H[i].n = n;
}

static Item pop(void) {
    Item top = H[0], last = H[--hn];
    long i = 0;
    for (;;) {
        long c = 2 * i + 1;
        if (c >= hn) break;
        if (c + 1 < hn && H[c + 1].f < H[c].f) c++;
        if (H[c].f >= last.f) break;
        H[i] = H[c]; i = c;
    }
    H[i] = last;
    return top;
}

/* Kept together so that looking at a state costs one cache miss, not three. */
typedef struct {
    float g;                        /* cost so far */
    int prev;
    int mark;                       /* search number, + 1 bit for "settled" */
} State;
static State *T;
static long cap;
static int run;

int neat_route(int NX, int NY, int NL, const unsigned char *hard,
               const float *extra, const unsigned char *vhard,
               const float *vextra, const int *src, const float *srcc,
               int nsrc, const unsigned char *tgt, const int *box,
               const int *grain, double bias, double diag, double bend, double corner,
               double via, double rush, int *out, int outcap, double *cost)
{
    static const int DX[8] = { 1, 1, 0, -1, -1, -1, 0, 1 };
    static const int DY[8] = { 0, 1, 1, 1, 0, -1, -1, -1 };
    const long A = (long) NX * NY, N = A * NL * 9;
    if (N > cap) {
        free(T);
        T = (State *) calloc(N, sizeof(State));
        cap = N; run = 0;
        if (!T) { cap = 0; return -2; }
    }
    if (++run > 1000000000) { memset(T, 0, cap * sizeof(State)); run = 1; }
    const int open = 2 * run, shut = 2 * run + 1;
    hn = 0;

    /* least cost of getting to the box, as if nothing were in the way */
    const double slant = fmin(1.0, 1.41421356 * diag - 1.0);
#define EST(x, y) ({ \
        double dx_ = (x) < box[0] ? box[0] - (x) : (x) > box[2] ? (x) - box[2] : 0; \
        double dy_ = (y) < box[1] ? box[1] - (y) : (y) > box[3] ? (y) - box[3] : 0; \
        rush * (dx_ > dy_ ? dx_ + slant * dy_ : dy_ + slant * dx_); })

    for (int i = 0; i < nsrc; i++) {
        int L = src[3 * i], x = src[3 * i + 1], y = src[3 * i + 2];
        long c = L * A + (long) y * NX + x;
        if (hard[c]) continue;
        long k = c * 9 + 8;
        if (T[k].mark == open && T[k].g <= srcc[i]) continue;
        T[k].mark = open; T[k].g = srcc[i]; T[k].prev = -1;
        push((float) (srcc[i] + EST(x, y)), (int) k);
    }
    long end = -1;
    while (hn) {
        Item it = pop();
        long k = it.n;
        if (T[k].mark == shut) continue;
        T[k].mark = shut;
        long c = k / 9;
        int d0 = (int) (k % 9), L = (int) (c / A);
        long q = c % A;
        int y = (int) (q / NX), x = (int) (q % NX);
        if (tgt[c]) { end = k; break; }
        double g = T[k].g;
        for (int d = 0; d < 8; d++) {
            int turn = 0;
            if (d0 < 8) {
                turn = abs(d - d0);
                if (turn > 4) turn = 8 - turn;
                if (turn > 2) continue;
            }
            int nx = x + DX[d], ny = y + DY[d];
            if (nx < 0 || ny < 0 || nx >= NX || ny >= NY) continue;
            long nc = L * A + (long) ny * NX + nx;
            if (hard[nc]) continue;
            if ((d & 1) && (hard[L * A + (long) y * NX + nx] ||
                            hard[L * A + (long) ny * NX + x])) continue;
            double step = (d & 1) ? 1.41421356 * diag : 1.0;
            if (!(d & 1) && grain[L] >= 0 && (d % 4 == 0) != (grain[L] == 0))
                step *= bias;
            double ng = g + step * (1.0 + extra[nc]) +
                        (turn == 1 ? bend : turn == 2 ? corner : 0.0);
            long nk = nc * 9 + d;
            if (T[nk].mark == shut || (T[nk].mark == open && T[nk].g <= ng)) continue;
            T[nk].mark = open; T[nk].g = (float) ng; T[nk].prev = (int) k;
            push((float) (ng + EST(nx, ny)), (int) nk);
        }
        if (d0 < 8 || T[k].prev < 0) {
            if (vhard[q]) continue;
            for (int m = 0; m < NL; m++) {
                if (m == L || hard[m * A + q]) continue;
                double ng = g + via + vextra[q];
                long nk = (m * A + q) * 9 + 8;
                if (T[nk].mark == shut || (T[nk].mark == open && T[nk].g <= ng)) continue;
                T[nk].mark = open; T[nk].g = (float) ng; T[nk].prev = (int) k;
                push((float) (ng + EST(x, y)), (int) nk);
            }
        }
    }
    if (end < 0) return -1;
    *cost = T[end].g;
    int n = 0;
    for (long k = end; k >= 0; k = T[k].prev) n++;
    if (n > outcap) return -2;
    int i = n;
    for (long k = end; k >= 0; k = T[k].prev) {
        long c = k / 9, q = c % A;
        i--;
        out[3 * i] = (int) (c / A);
        out[3 * i + 1] = (int) (q % NX);
        out[3 * i + 2] = (int) (q / NX);
    }
    return n;
}

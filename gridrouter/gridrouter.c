/*
 * gridrouter.c - PCB maze router core (two layers by default).  See gridrouter.h.
 *
 * Search order is bit-for-bit that of the Python reference: heap entries are
 * ordered by (f, d, layer, idx, dir) exactly like the reference's heapq
 * tuples, and no two entries are ever equal, so the pop sequence (and so the
 * path, not just its cost) is independent of the heap implementation.
 */
#include "gridrouter.h"

#include <stdlib.h>
#include <string.h>

typedef struct { int32_t net, next; } rt_node;
typedef struct { uint32_t *a; int32_t n, cap; } rt_vec;
/* A reservation (rt_reserve): its net, its state and the (g * nc + idx) cells it holds. */
#define RES_FREE 0                          /* released (or never made) */
#define RES_ACTIVE RT_RES_ACTIVE
#define RES_USED RT_RES_USED
typedef struct { int32_t net, state; rt_vec cells; } rt_res;
/* Heap entry: f << 96 | d << 64 | ord << 32 | sid, compared as one integer.
 * ord = layer << 31 | j << 18 | i << 5 | dir orders
 * exactly like the reference's (layer, idx, dir) because idx = j * nx + i, i < nx.
 * sid = (layer * nc + idx) * K + dir indexes the state array.
 * rt_search_ml (any number of layers) swaps the two low words: f << 96 | d << 64 |
 * sid << 32 | pos, pos = j << 18 | i << 5 | dir.  sid orders like (layer, idx, dir)
 * too, so both keys pop in the reference's order; there KEY_ORD gives sid and
 * KEY_SID gives pos. */
#if defined(__SIZEOF_INT128__) && !defined(RT_NO_INT128)
typedef unsigned __int128 rt_key;
#define KEY_LT(a, b) ((a) < (b))
#define KEY_F(x) ((uint32_t)((x) >> 96))
#define KEY_D(x) ((uint32_t)((x) >> 64))
#define KEY_ORD(x) ((uint32_t)((x) >> 32))
#define KEY_SID(x) ((uint32_t)(x))
#define HKEY(f, d, ord, sid) (((rt_key)(uint32_t)(f) << 96) | ((rt_key)(uint32_t)(d) << 64) | \
                              ((rt_key)(uint32_t)(ord) << 32) | (rt_key)(uint32_t)(sid))
#else
/* No 128-bit integer (MSVC, 32-bit targets): the same key as two 64-bit halves,
 * hi = f << 32 | d, lo = ord << 32 | sid, compared hi first.  Same order. */
typedef struct { uint64_t hi, lo; } rt_key;
static inline int key_lt(rt_key a, rt_key b)
{
    return a.hi < b.hi || (a.hi == b.hi && a.lo < b.lo);
}
static inline rt_key hkey(uint32_t f, uint32_t d, uint32_t ord, uint32_t sid)
{
    rt_key k;
    k.hi = (uint64_t)f << 32 | d;
    k.lo = (uint64_t)ord << 32 | sid;
    return k;
}
#define KEY_LT(a, b) key_lt((a), (b))
#define KEY_F(x) ((uint32_t)((x).hi >> 32))
#define KEY_D(x) ((uint32_t)(x).hi)
#define KEY_ORD(x) ((uint32_t)((x).lo >> 32))
#define KEY_SID(x) ((uint32_t)(x).lo)
#define HKEY(f, d, ord, sid) hkey((uint32_t)(f), (uint32_t)(d), (uint32_t)(ord), (uint32_t)(sid))
#endif
typedef struct { rt_key *a; uint32_t n, cap; } rt_bucket;
/* Search state sid = (layer * nc + idx) * K + dir: dist[sid] and prevd[sid], the
 * direction of the predecessor state (its cell follows from this state's own
 * direction), NOPREV for a source. */
#define NOPREV 0xFF
#define ORD(layer, i, j, dr) \
    (((uint32_t)(layer) << 31) | ((uint32_t)(j) << 18) | ((uint32_t)(i) << 5) | (uint32_t)(dr))
/* rt_search_ml: the low word of the key, and prevd = pred_layer << 5 | pred_dir
 * (at most 7 << 5 | 16 = 240 < NOPREV) */
#define POS(i, j, dr) (((uint32_t)(j) << 18) | ((uint32_t)(i) << 5) | (uint32_t)(dr))
#define RT_MAXG (RT_MAXL * RT_MAXLEV)
#define RT_NUV (RT_MAXNV + RT_MAXL)         /* byte planes: no-via planes, then cut planes */
#define NUV(r) ((r)->nnv + (r)->ncut)

struct rt_router {
    int32_t nx, ny, nc, nd, K;
    int32_t nl, nlev, ng;                   /* layers, levels, value grids nl * nlev (= novia's g) */
    int32_t dx[RT_MAXDIRS], dy[RT_MAXDIRS];
    int32_t step[RT_MAXL][RT_MAXDIRS];
    int32_t turn[RT_MAXDIRS + 1][RT_MAXDIRS];
    int32_t via_cost, rip_cost, h_max, h_min, h_off;
    int32_t layer_cost[RT_MAXL][RT_MAXL];   /* [from][to] */
    int32_t via_base;                       /* layer_cost's base via cost (rt_set_via_base) */
    int32_t mode[RT_MAXL];                  /* RT_MODE_* */
    uint32_t route_mask;                    /* bit l: layer l is not RT_MODE_NONE */
    int legacy;                             /* rt_search allowed: 2 layers, both route, symmetric cost */

    int32_t *val[RT_MAXG], *hard[RT_MAXG];  /* g = level * nl + layer */
    /* No-via planes s = 0 .. nnv - 1 (rt_set_novia_planes; 1 by default): owner grid
     * g = ng + s.  Plane 0 is the router's novia.  The cut planes p = 0 .. ncut - 1
     * (rt_set_cut_planes) follow them: byte plane s = nnv + p, owner grid g = ng + nnv + p,
     * kept exactly like a no-via plane (permanent value, ownership lists, rip, pins). */
    int32_t nnv, ncut;
    uint8_t *novia[RT_NUV], *hard_novia[RT_NUV];
    int snapped, oom;

    int32_t *head[RT_MAXG + RT_NUV];        /* per cell: first ownership node, -1 none */
    rt_node *nodes;
    int32_t nnodes, capnodes, freelist;
    rt_vec *owned;                          /* per net: g * nc + idx it owns */
    int32_t nowned;

    /* Pinned owners (rt_pin) and the base grids.  While an owner is pinned, base[g]
     * and base_novia hold the permanent claims only (no pins), every perm_claim also
     * writes them, and at every cell
     *   hard = base folded with the pinned owners in the cell's ownership list,
     *   val  = hard folded with every owner in that list (as rt_rip computes it).
     * Owner identity: an ownership node's net field is the owner, and the value it
     * folds is owner_net() of it; today an owner is a net (0 < net < RT_BLOCK) and is
     * its own value.  A later owner kind (a reservation id mapped to its net) gets ids
     * of its own, an owned list and a pinned flag, and folds through the same
     * cell_values() / refold_owned() / settle_pins(). */
    int32_t *base[RT_MAXG];                 /* NULL while no owner is pinned */
    uint8_t *base_novia[RT_NUV];            /* base_novia[0] != NULL iff the base exists */
    uint8_t *pinned;                        /* per net < npinned: 1 = pinned */
    int32_t npinned;                        /* size of pinned[] */
    int32_t npins;                          /* number of pinned nets */
    /* Reservations (rt_reserve): owner id -rid in the ownership nodes, value grids only.
     * An active one is a pinned owner (folded into hard and val); a used one folds into
     * neither (its cells stay listed, so rt_res_set can restore it).  The base exists iff
     * npins > 0 or nres > 0. */
    rt_res *res;                            /* per rid < capres; res[0] unused */
    int32_t capres, nextres;                /* size of res[]; the next rid */
    int32_t nres, nused;                    /* live reservations; of them used */

    int32_t *dist;                          /* per search state, INT32_MAX = unreached */
    uint8_t *prevd;                         /* per search state: predecessor's direction */
    uint32_t *touched;                      /* states whose dist was set this search */
    size_t ntouched, captouched;
    uint32_t *tmark;                        /* per (layer, cell): tgen of the search that targets it */
    uint32_t *bmark;                        /* per (layer, cell): tgen of the search that bans it */
    uint32_t *vbmark;                       /* per cell: tgen of the search that bans a via there */
    uint32_t tgen;
    rt_bucket *bk;                          /* priority queue: a binary heap per f < RT_FBUCKETS */
    uint32_t nbk, bcur, bmax;
    size_t hn, nb;                          /* entries in all, in the buckets */
    rt_key *ov;                             /* entries with f >= RT_FBUCKETS: one binary heap */
    uint32_t nov, capov;
    int32_t *path;
    int32_t npath, cappath;
    int64_t stat_push, stat_pop, stat_maxheap;     /* last search */
    int32_t last_status;                    /* last search: RT_S_FOUND, RT_S_EXHAUSTED or RT_S_MAX_COST */
#ifdef RT_TRACE
    uint32_t *tr_cell;                      /* caller's buffer, NULL = off */
    int32_t *tr_cost;                       /* optional: d (cost so far) of that first expansion */
    int32_t tr_cap, tr_n;                   /* buffer capacity; distinct cells the last search expanded */
    uint32_t *tr_mark;                      /* per (layer, cell): tgen of the search that recorded it */
#endif

    int32_t *disc[RT_MAXR + 1];
    int32_t ndisc[RT_MAXR + 1];

    /* Planes (rt_set_plane) and links layers (rt_set_links_area). */
    uint8_t *outline[RT_MAXL];              /* per cut plane: 1 = the plane may be there */
    /* per cut plane: the neck test's levels, squared distances in cells (0, 0: none), and
     * its counts: [0, K) cached (now), [K, 2K) and [2K, 3K) scratch (with a candidate's base,
     * with all of it), K = hi2 - lo2 + 1 (the pieces at level hi2 - k at index k) */
    int32_t nlo2[RT_MAXL], nhi2[RT_MAXL];
    int32_t *pc_lev[RT_MAXL];
    uint32_t cutgen;                        /* bumped by everything that may change a cut plane */
    uint32_t pc_gen[RT_MAXL];               /* per cut plane: cutgen of the cached counts + 1 */
    int32_t pc_raw[RT_MAXL], pc_er[RT_MAXL];
    uint8_t *larea[RT_MAXL];                /* per layer: its links area, NULL = not a links layer */
    int32_t lr2[RT_MAXL];                   /* per layer: squared link radius in cells */
    uint8_t *lmask[RT_MAXL];                /* per layer: the links mask of the current search */
    /* scratch of rt_plane_split / the links masks (allocated on first use) */
    uint8_t *sp_set, *sp_feat;
    int32_t *sp_d, *sp_stack, *sp_v, *sp_f, *sp_uf;
    uint32_t *sp_vmark, sp_vgen;
    double *sp_z;
};

static inline int32_t claim_val(int32_t v, int32_t net)
{
    return v == 0 ? net : (v != net ? RT_BLOCK : v);
}

/* The value an owner (an ownership node's net field) folds into a cell: a net (o > 0) is
 * its own value; a reservation (o = -rid) folds its net. */
static inline int32_t owner_net(const rt_router *r, int32_t o)
{
    return o > 0 ? o : r->res[-o].net;
}

/* Folded into hard: a pinned net, or an active reservation. */
static inline int owner_pinned(const rt_router *r, int32_t o)
{
    return o > 0 ? (o < r->npinned && r->pinned[o]) : (o < 0 && r->res[-o].state == RES_ACTIVE);
}

/* Folded into val: every net, and an active reservation (a used one folds nowhere). */
static inline int owner_live(const rt_router *r, int32_t o)
{
    return o > 0 || r->res[-o].state == RES_ACTIVE;
}

rt_router *rt_new_ml(int32_t nx, int32_t ny, int32_t nd, const int32_t *dx, const int32_t *dy,
                     int32_t nl, int32_t nlev, const int32_t *step, const int32_t *turn,
                     const int32_t *layer_cost, const int32_t *mode, int32_t rip_cost,
                     int32_t h_max, int32_t h_min, int32_t h_off)
{
    if (nx < 1 || ny < 1 || nx > RT_MAXSIDE || ny > RT_MAXSIDE || nd < 1 || nd > RT_MAXDIRS)
        return NULL;
    if (nl < 2 || nl > RT_MAXL || nlev < 2 || nlev > RT_MAXLEV)
        return NULL;
    for (int l = 0; l < nl; l++)
        if (mode[l] < RT_MODE_ROUTE || mode[l] > RT_MODE_NONE)
            return NULL;
    int64_t nc = (int64_t)nx * ny, ng = (int64_t)nl * nlev;
    /* owned codes g * nc + idx (g <= ng: novia) are uint32; search states
     * (layer * nc + idx) * K + dir are int32 */
    if (nc * (ng + 1) > UINT32_MAX || nc * nl * (nd + 1) > INT32_MAX)
        return NULL;
    rt_router *r = calloc(1, sizeof *r);
    if (!r)
        return NULL;
    r->nx = nx;
    r->ny = ny;
    r->nc = (int32_t)nc;
    r->nd = nd;
    r->K = nd + 1;
    r->nl = nl;
    r->nlev = nlev;
    r->ng = (int32_t)ng;
    for (int k = 0; k < nd; k++) {
        r->dx[k] = dx[k];
        r->dy[k] = dy[k];
        for (int l = 0; l < nl; l++)
            r->step[l][k] = step[l * nd + k];
    }
    for (int a = 0; a <= nd; a++)
        for (int b = 0; b < nd; b++)
            r->turn[a][b] = turn[a * nd + b];
    for (int a = 0; a < nl; a++) {
        for (int b = 0; b < nl; b++)
            r->layer_cost[a][b] = layer_cost[a * nl + b];
        r->mode[a] = mode[a];
        if (mode[a] != RT_MODE_NONE)
            r->route_mask |= 1u << a;
    }
    r->via_cost = layer_cost[1];            /* rt_search's via cost (layer 0 to 1) */
    r->via_base = layer_cost[1];            /* until rt_set_via_base; rt_new: its via_cost */
    r->legacy = nl == 2 && layer_cost[1] == layer_cost[2] && mode[0] == RT_MODE_ROUTE &&
                mode[1] == RT_MODE_ROUTE;
    r->rip_cost = rip_cost;
    r->h_max = h_max;
    r->h_min = h_min;
    r->h_off = h_off;
    r->freelist = -1;
    int ok = 1;
    for (int g = 0; g < r->ng; g++) {
        r->val[g] = calloc((size_t)nc, sizeof(int32_t));
        r->hard[g] = calloc((size_t)nc, sizeof(int32_t));
        ok &= r->val[g] && r->hard[g];
    }
    r->nnv = 1;
    r->novia[0] = calloc((size_t)nc, 1);
    r->hard_novia[0] = calloc((size_t)nc, 1);
    ok &= r->novia[0] && r->hard_novia[0];
    for (int g = 0; g <= r->ng; g++) {
        r->head[g] = malloc((size_t)nc * sizeof(int32_t));
        ok &= r->head[g] != NULL;
        if (r->head[g])
            memset(r->head[g], 0xff, (size_t)nc * sizeof(int32_t));
    }
    r->tmark = calloc((size_t)nc * nl, sizeof(uint32_t));
    ok &= r->tmark != NULL;
    if (!ok) {
        rt_free(r);
        return NULL;
    }
    return r;
}

rt_router *rt_new(int32_t nx, int32_t ny, int32_t nd, const int32_t *dx, const int32_t *dy,
                  const int32_t *step, const int32_t *turn, int32_t via_cost, int32_t rip_cost,
                  int32_t h_max, int32_t h_min, int32_t h_off)
{
    const int32_t layer_cost[4] = {via_cost, via_cost, via_cost, via_cost};
    const int32_t mode[2] = {RT_MODE_ROUTE, RT_MODE_ROUTE};
    return rt_new_ml(nx, ny, nd, dx, dy, 2, 2, step, turn, layer_cost, mode, rip_cost, h_max,
                     h_min, h_off);
}

void rt_free(rt_router *r)
{
    if (!r)
        return;
    for (int g = 0; g < r->ng; g++) {
        free(r->val[g]);
        free(r->hard[g]);
    }
    for (int g = 0; g < r->ng + NUV(r); g++)
        free(r->head[g]);
    for (int g = 0; g < r->ng; g++)
        free(r->base[g]);
    for (int s = 0; s < NUV(r); s++) {
        free(r->base_novia[s]);
        free(r->novia[s]);
        free(r->hard_novia[s]);
    }
    for (int l = 0; l < RT_MAXL; l++) {
        free(r->outline[l]);
        free(r->pc_lev[l]);
        free(r->larea[l]);
        free(r->lmask[l]);
    }
    free(r->sp_set);
    free(r->sp_feat);
    free(r->sp_d);
    free(r->sp_stack);
    free(r->sp_v);
    free(r->sp_f);
    free(r->sp_uf);
    free(r->sp_vmark);
    free(r->sp_z);
    free(r->pinned);
    for (int32_t k = 0; k < r->capres; k++)
        free(r->res[k].cells.a);
    free(r->res);
    free(r->nodes);
    for (int32_t k = 0; k < r->nowned; k++)
        free(r->owned[k].a);
    free(r->owned);
    free(r->dist);
    free(r->prevd);
    free(r->touched);
    free(r->tmark);
    free(r->bmark);
    free(r->vbmark);
#ifdef RT_TRACE
    free(r->tr_mark);
#endif
    for (uint32_t f = 0; f < r->nbk; f++)
        free(r->bk[f].a);
    free(r->bk);
    free(r->ov);
    free(r->path);
    for (int k = 0; k <= RT_MAXR; k++)
        free(r->disc[k]);
    free(r);
}

static inline int bad_grid(const rt_router *r, int32_t level, int32_t layer)
{
    return level < 0 || level >= r->nlev || layer < 0 || layer >= r->nl;
}

int32_t *rt_grid(rt_router *r, int32_t level, int32_t layer)
{
    if (bad_grid(r, level, layer))
        return NULL;
    return r->val[level * r->nl + layer];
}

int32_t *rt_hard(rt_router *r, int32_t level, int32_t layer)
{
    if (bad_grid(r, level, layer))
        return NULL;
    return r->hard[level * r->nl + layer];
}

uint8_t *rt_novia(rt_router *r) { return r->novia[0]; }
uint8_t *rt_hard_novia(rt_router *r) { return r->hard_novia[0]; }
int rt_snapped(rt_router *r) { return r->snapped; }

uint8_t *rt_novia_plane(rt_router *r, int32_t s)
{
    return (r && s >= 0 && s < r->nnv) ? r->novia[s] : NULL;
}

uint8_t *rt_hard_novia_plane(rt_router *r, int32_t s)
{
    return (r && s >= 0 && s < r->nnv) ? r->hard_novia[s] : NULL;
}

int rt_novia_planes(rt_router *r)
{
    return r ? r->nnv : RT_EARG;
}

/* The byte planes (no-via planes, then cut planes) from `from` to n in all: the extra ones
 * freed, the new ones empty.  Only on a new router (the caller checks). */
static int resize_planes(rt_router *r, int32_t from, int32_t n)
{
    size_t nc = (size_t)r->nc;
    if ((int64_t)r->nc * (r->ng + n) > UINT32_MAX)
        return RT_EARG;                     /* owned codes g * nc + idx are uint32 */
    for (int s = n; s < from; s++) {        /* fewer planes: free the extra ones */
        free(r->novia[s]);
        free(r->hard_novia[s]);
        free(r->head[r->ng + s]);
        r->novia[s] = r->hard_novia[s] = NULL;
        r->head[r->ng + s] = NULL;
    }
    for (int s = from; s < n; s++) {
        r->novia[s] = calloc(nc, 1);
        r->hard_novia[s] = calloc(nc, 1);
        r->head[r->ng + s] = malloc(nc * sizeof(int32_t));
        if (!r->novia[s] || !r->hard_novia[s] || !r->head[r->ng + s]) {
            for (int k = from; k <= s; k++) {
                free(r->novia[k]);
                free(r->hard_novia[k]);
                free(r->head[r->ng + k]);
                r->novia[k] = r->hard_novia[k] = NULL;
                r->head[r->ng + k] = NULL;
            }
            return RT_ENOMEM;               /* unchanged */
        }
        memset(r->head[r->ng + s], 0xff, nc * sizeof(int32_t));
    }
    return 0;
}

int rt_set_novia_planes(rt_router *r, int32_t n)
{
    if (!r || n < 1 || n > RT_MAXNV)
        return RT_EARG;
    if (r->snapped || r->nnodes || r->base_novia[0] || r->ncut)
        return RT_ESTATE;                   /* only on a new router, before the cut planes */
    int e = resize_planes(r, r->nnv, n);
    if (e)
        return e;
    r->nnv = n;
    return 0;
}

int rt_set_cut_planes(rt_router *r, int32_t n)
{
    if (!r || n < 0 || n > RT_MAXL)
        return RT_EARG;
    if (r->snapped || r->nnodes || r->base_novia[0])
        return RT_ESTATE;                   /* only on a new router */
    int e = resize_planes(r, NUV(r), r->nnv + n);
    if (e)
        return e;
    for (int p = n; p < r->ncut; p++) {
        free(r->outline[p]);
        free(r->pc_lev[p]);
        r->outline[p] = NULL;
        r->pc_lev[p] = NULL;
        r->nlo2[p] = r->nhi2[p] = 0;
    }
    r->ncut = n;
    r->cutgen++;
    return 0;
}

int rt_cut_planes(rt_router *r)
{
    return r ? r->ncut : RT_EARG;
}

uint8_t *rt_cut_plane(rt_router *r, int32_t p)
{
    return (r && p >= 0 && p < r->ncut) ? r->novia[r->nnv + p] : NULL;
}

uint8_t *rt_hard_cut_plane(rt_router *r, int32_t p)
{
    return (r && p >= 0 && p < r->ncut) ? r->hard_novia[r->nnv + p] : NULL;
}

int rt_set_via_base(rt_router *r, int32_t base)
{
    if (!r || base < 0)
        return RT_EARG;
    r->via_base = base;
    return 0;
}

/* ---- occupancy ---------------------------------------------------------- */

static const int32_t *get_disc(rt_router *r, int32_t rad, int32_t *n)
{
    if (rad < 0 || rad > RT_MAXR)
        return NULL;
    if (!r->disc[rad]) {
        int32_t side = 2 * rad + 1, cnt = 0;
        int32_t *d = malloc((size_t)side * side * 2 * sizeof(int32_t));
        if (!d)
            return NULL;
        /* reference: dx*dx + dy*dy < (r + 0.5)^2  <=>  <= r*r + r for integers */
        int32_t lim = rad * rad + rad;
        for (int32_t a = -rad; a <= rad; a++)
            for (int32_t b = -rad; b <= rad; b++)
                if (a * a + b * b <= lim) {
                    d[2 * cnt] = a;
                    d[2 * cnt + 1] = b;
                    cnt++;
                }
        r->disc[rad] = d;
        r->ndisc[rad] = cnt;
    }
    *n = r->ndisc[rad];
    return r->disc[rad];
}

static void perm_claim(rt_router *r, int g, int32_t idx, int32_t net)
{
    if (r->base_novia[0]) {                 /* a pin exists: the base grids get it too */
        if (g < r->ng)
            r->base[g][idx] = claim_val(r->base[g][idx], net);
        else
            r->base_novia[g - r->ng][idx] = 1;
    }
    if (g < r->ng) {
        r->hard[g][idx] = claim_val(r->hard[g][idx], net);
        r->val[g][idx] = claim_val(r->val[g][idx], net);
    } else {
        r->hard_novia[g - r->ng][idx] = 1;
        r->novia[g - r->ng][idx] = 1;
    }
}

static int vec_push(rt_vec *v, uint32_t x)
{
    if (v->n == v->cap) {
        int32_t cap = v->cap ? v->cap * 2 : 256;
        uint32_t *a = realloc(v->a, (size_t)cap * sizeof *a);
        if (!a)
            return -1;
        v->a = a;
        v->cap = cap;
    }
    v->a[v->n++] = x;
    return 0;
}

static rt_vec *owned_of(rt_router *r, int32_t net, int create)
{
    if (net >= r->nowned) {
        if (!create)
            return NULL;
        int32_t cap = r->nowned ? r->nowned : 64;
        while (cap <= net)
            cap *= 2;
        rt_vec *o = realloc(r->owned, (size_t)cap * sizeof *o);
        if (!o)
            return NULL;
        memset(o + r->nowned, 0, (size_t)(cap - r->nowned) * sizeof *o);
        r->owned = o;
        r->nowned = cap;
    }
    return &r->owned[net];
}

/* Owner o (a net, or -rid) owns cell idx of owner grid g: a node at the head of the cell's
 * list, and g * nc + idx pushed to v (unless v is NULL).  1 if o owns the cell already
 * (nothing done), 0 if added, -1 out of memory (r->oom set, nothing changed). */
static int add_node(rt_router *r, int g, int32_t idx, int32_t o, rt_vec *v)
{
    int32_t *h = &r->head[g][idx];
    int32_t k;
    for (k = *h; k >= 0; k = r->nodes[k].next)
        if (r->nodes[k].net == o)
            return 1;
    if (r->freelist >= 0) {
        k = r->freelist;
        r->freelist = r->nodes[k].next;
    } else {
        if (r->nnodes == r->capnodes) {
            int32_t cap = r->capnodes ? r->capnodes * 2 : 65536;
            rt_node *nn = realloc(r->nodes, (size_t)cap * sizeof *nn);
            if (!nn) {
                r->oom = 1;
                return -1;
            }
            r->nodes = nn;
            r->capnodes = cap;
        }
        k = r->nnodes++;
    }
    if (v && vec_push(v, (uint32_t)g * (uint32_t)r->nc + (uint32_t)idx)) {
        r->nodes[k].next = r->freelist;
        r->freelist = k;
        r->oom = 1;
        return -1;
    }
    r->nodes[k].net = o;
    r->nodes[k].next = *h;
    *h = k;
    return 0;
}

static void dyn_claim(rt_router *r, int g, int32_t idx, int32_t net)
{
    int32_t *h = &r->head[g][idx];
    int32_t k;
    for (k = *h; k >= 0; k = r->nodes[k].next)
        if (r->nodes[k].net == net)
            return;                         /* already owns it, value already accounts for it */
    rt_vec *v = owned_of(r, net, 1);
    if (!v) {
        r->oom = 1;
        return;
    }
    if (r->freelist >= 0) {
        k = r->freelist;
        r->freelist = r->nodes[k].next;
    } else {
        if (r->nnodes == r->capnodes) {
            int32_t cap = r->capnodes ? r->capnodes * 2 : 65536;
            rt_node *nn = realloc(r->nodes, (size_t)cap * sizeof *nn);
            if (!nn) {
                r->oom = 1;
                return;
            }
            r->nodes = nn;
            r->capnodes = cap;
        }
        k = r->nnodes++;
    }
    if (vec_push(v, (uint32_t)g * (uint32_t)r->nc + (uint32_t)idx)) {
        r->nodes[k].next = r->freelist;
        r->freelist = k;
        r->oom = 1;
        return;
    }
    r->nodes[k].net = net;
    r->nodes[k].next = *h;
    *h = k;
    if (g < r->ng)
        r->val[g][idx] = claim_val(r->val[g][idx], net);
    else
        r->novia[g - r->ng][idx] = 1;
    if (r->npins && owner_pinned(r, net)) {     /* a pinned owner's claim is also hard */
        if (g < r->ng)
            r->hard[g][idx] = claim_val(r->hard[g][idx], owner_net(r, net));
        else if (!r->hard_novia[g - r->ng][idx])
            r->hard_novia[g - r->ng][idx] = 1;
    }
}

static inline void claim(rt_router *r, int g, int32_t idx, int32_t net)
{
    if (r->snapped && net > 0 && net < RT_BLOCK)
        dyn_claim(r, g, idx, net);
    else
        perm_claim(r, g, idx, net);
}

static int finish(rt_router *r)
{
    if (r->oom) {
        r->oom = 0;
        return RT_ENOMEM;
    }
    return 0;
}

int rt_claim_rect(rt_router *r, int32_t net, int32_t level, int32_t layer,
                  int32_t i0, int32_t j0, int32_t i1, int32_t j1)
{
    if (bad_grid(r, level, layer))
        return RT_EARG;
    if (i0 < 0) i0 = 0;
    if (j0 < 0) j0 = 0;
    if (i1 > r->nx - 1) i1 = r->nx - 1;
    if (j1 > r->ny - 1) j1 = r->ny - 1;
    int g = level * r->nl + layer;
    for (int32_t j = j0; j <= j1; j++)
        for (int32_t i = i0; i <= i1; i++)
            perm_claim(r, g, j * r->nx + i, net);
    return 0;
}

int rt_novia_rect_n(rt_router *r, int32_t s, int32_t i0, int32_t j0, int32_t i1, int32_t j1)
{
    if (s < 0 || s >= r->nnv)
        return RT_EARG;
    if (i0 < 0) i0 = 0;
    if (j0 < 0) j0 = 0;
    if (i1 > r->nx - 1) i1 = r->nx - 1;
    if (j1 > r->ny - 1) j1 = r->ny - 1;
    for (int32_t j = j0; j <= j1; j++)
        for (int32_t i = i0; i <= i1; i++)
            perm_claim(r, r->ng + s, j * r->nx + i, 1);
    return 0;
}

int rt_novia_rect(rt_router *r, int32_t i0, int32_t j0, int32_t i1, int32_t j1)
{
    return rt_novia_rect_n(r, 0, i0, j0, i1, j1);
}

int rt_block_vias(rt_router *r, int32_t net, int32_t s, int32_t i0, int32_t j0, int32_t i1,
                  int32_t j1)
{
    if (!r || s < 0 || s >= r->nnv)
        return RT_EARG;
    if (i0 < 0) i0 = 0;
    if (j0 < 0) j0 = 0;
    if (i1 > r->nx - 1) i1 = r->nx - 1;
    if (j1 > r->ny - 1) j1 = r->ny - 1;
    for (int32_t j = j0; j <= j1; j++)
        for (int32_t i = i0; i <= i1; i++)
            claim(r, r->ng + s, j * r->nx + i, net);
    return finish(r);
}

static int disc_claim(rt_router *r, int32_t net, int g, int32_t i, int32_t j, int32_t rad)
{
    int32_t n;
    const int32_t *d = get_disc(r, rad, &n);
    if (!d)
        return rad < 0 || rad > RT_MAXR ? RT_EARG : RT_ENOMEM;
    int32_t nx = r->nx, ny = r->ny;
    for (int32_t k = 0; k < n; k++) {
        int32_t a = i + d[2 * k], b = j + d[2 * k + 1];
        if (a >= 0 && a < nx && b >= 0 && b < ny)
            claim(r, g, b * nx + a, net);
    }
    return 0;
}

/* Disc of radius rad[lev] on (lev, layer) for lev = 0 .. nrad - 1, in level order. */
static int disc_levels(rt_router *r, int32_t net, int32_t layer, int32_t i, int32_t j,
                       const int32_t *rad, int nrad)
{
    for (int lev = 0; lev < nrad; lev++) {
        int e = disc_claim(r, net, lev * r->nl + layer, i, j, rad[lev]);
        if (e)
            return e;
    }
    return 0;
}

static int claim_disc_n(rt_router *r, int32_t net, int32_t layer, int32_t i, int32_t j,
                        const int32_t *rad, int nrad)
{
    if (layer < 0 || layer >= r->nl)
        return RT_EARG;
    int e = disc_levels(r, net, layer, i, j, rad, nrad);
    return e ? e : finish(r);
}

static int claim_path_n(rt_router *r, int32_t net, const int32_t *cells, int32_t n,
                        const int32_t *rad, int nrad)
{
    for (int32_t k = 0; k < n; k++) {
        int32_t c = cells[k];
        if (c < 0 || c >= r->nl * r->nc)
            return RT_EARG;
        int32_t layer = c / r->nc, idx = c % r->nc;
        int e = claim_disc_n(r, net, layer, idx % r->nx, idx / r->nx, rad, nrad);
        if (e)
            return e;
    }
    return 0;
}

/* Every layer in order, each in level order, then the no-via discs: radius nvrad[s] on
 * plane s for s < nnvrad (a negative radius: no claim on that plane). */
static int add_via_n(rt_router *r, int32_t net, int32_t i, int32_t j, const int32_t *rad,
                     int nrad, const int32_t *nvrad, int nnvrad)
{
    int e = 0;
    for (int32_t layer = 0; layer < r->nl && !e; layer++)
        e = claim_disc_n(r, net, layer, i, j, rad, nrad);
    for (int s = 0; s < nnvrad && !e; s++)                  /* via centre spacing */
        if (nvrad[s] >= 0)
            e = disc_claim(r, net, r->ng + s, i, j, nvrad[s]);
    return e ? e : finish(r);
}

int rt_claim_disc(rt_router *r, int32_t net, int32_t layer, int32_t i, int32_t j,
                  int32_t r_t, int32_t r_w)
{
    const int32_t rad[2] = {r_t, r_w};
    return claim_disc_n(r, net, layer, i, j, rad, 2);
}

int rt_claim_path(rt_router *r, int32_t net, const int32_t *cells, int32_t n,
                  int32_t r_t, int32_t r_w)
{
    const int32_t rad[2] = {r_t, r_w};
    return claim_path_n(r, net, cells, n, rad, 2);
}

int rt_add_via(rt_router *r, int32_t net, int32_t i, int32_t j, int32_t r_t, int32_t r_w,
               int32_t r_space)
{
    const int32_t rad[2] = {r_t, r_w};
    return add_via_n(r, net, i, j, rad, 2, &r_space, 1);
}

int rt_claim_disc_ml(rt_router *r, int32_t net, int32_t layer, int32_t i, int32_t j,
                     const int32_t *rad)
{
    return claim_disc_n(r, net, layer, i, j, rad, r->nlev);
}

int rt_claim_path_ml(rt_router *r, int32_t net, const int32_t *cells, int32_t n,
                     const int32_t *rad)
{
    return claim_path_n(r, net, cells, n, rad, r->nlev);
}

int rt_add_via_ml(rt_router *r, int32_t net, int32_t i, int32_t j, const int32_t *rad,
                  int32_t r_space)
{
    return add_via_n(r, net, i, j, rad, r->nlev, &r_space, 1);
}

int rt_add_via_nv(rt_router *r, int32_t net, int32_t i, int32_t j, const int32_t *rad,
                  const int32_t *nvrad)
{
    return add_via_n(r, net, i, j, rad, r->nlev, nvrad, r->nnv);
}

/* ---- pinned owners and the base grids ------------------------------------------ */

static void free_base(rt_router *r)
{
    for (int g = 0; g < r->ng; g++) {
        free(r->base[g]);
        r->base[g] = NULL;
    }
    for (int s = 0; s < NUV(r); s++) {
        free(r->base_novia[s]);
        r->base_novia[s] = NULL;
    }
}

/* The base grids, made when the first owner is pinned: with nothing pinned, hard holds
 * exactly the permanent claims (and whatever was written into it directly). */
static int alloc_base(rt_router *r)
{
    size_t nc = (size_t)r->nc;
    for (int g = 0; g < r->ng; g++) {
        r->base[g] = malloc(nc * sizeof(int32_t));
        if (!r->base[g]) {
            free_base(r);
            return -1;
        }
        memcpy(r->base[g], r->hard[g], nc * sizeof(int32_t));
    }
    for (int s = 0; s < NUV(r); s++) {
        r->base_novia[s] = malloc(nc);
        if (!r->base_novia[s]) {
            free_base(r);
            return -1;
        }
        memcpy(r->base_novia[s], r->hard_novia[s], nc);
    }
    return 0;
}

/* What hard and val of value grid g at idx are from the base and the cell's ownership
 * list: hard = base folded with the pinned owners, val = hard folded with every owner
 * (rt_rip's fold), both in list order.  Needs the base grids. */
static inline void cell_values(const rt_router *r, int g, int32_t idx, int32_t *hard,
                               int32_t *val)
{
    int32_t x = r->base[g][idx];
    for (int32_t k = r->head[g][idx]; k >= 0; k = r->nodes[k].next)
        if (owner_pinned(r, r->nodes[k].net))
            x = claim_val(x, owner_net(r, r->nodes[k].net));
    *hard = x;
    for (int32_t k = r->head[g][idx]; k >= 0; k = r->nodes[k].next)
        if (owner_live(r, r->nodes[k].net))
            x = claim_val(x, owner_net(r, r->nodes[k].net));
    *val = x;
}

/* The same for novia: hard_novia keeps the base's value, else 1 if a pinned owner holds
 * the cell; novia is 1 if hard_novia is set or any owner holds it (rt_rip's rule). */
static inline void cell_novia(const rt_router *r, int s, int32_t idx, uint8_t *hard,
                              uint8_t *val)
{
    const int32_t *head = r->head[r->ng + s];
    uint8_t h = r->base_novia[s][idx];
    for (int32_t k = head[idx]; k >= 0 && !h; k = r->nodes[k].next)
        if (owner_pinned(r, r->nodes[k].net))
            h = 1;
    *hard = h;
    *val = (uint8_t)(h || head[idx] >= 0);
}

/* Recompute hard and val (novia) at every cell of v (g * nc + idx codes). */
static void refold_cells(rt_router *r, const rt_vec *v)
{
    uint32_t nc = (uint32_t)r->nc;
    for (int32_t e = 0; e < v->n; e++) {
        int g = (int)(v->a[e] / nc);
        int32_t idx = (int32_t)(v->a[e] % nc);
        if (g < r->ng) {
            cell_values(r, g, idx, &r->hard[g][idx], &r->val[g][idx]);
        } else {
            int s = g - r->ng;
            cell_novia(r, s, idx, &r->hard_novia[s][idx], &r->novia[s][idx]);
        }
    }
}

static void refold_owned(rt_router *r, int32_t o)
{
    if (o > 0 && o < r->nowned)
        refold_cells(r, &r->owned[o]);
}

int rt_pin(rt_router *r, int32_t net)
{
    if (!r || net <= 0 || net >= RT_BLOCK)
        return RT_EARG;
    if (!r->snapped)
        return RT_ESTATE;                   /* before a snapshot every claim is permanent */
    if (owner_pinned(r, net))
        return 0;
    if (net >= r->npinned) {
        int32_t cap = r->npinned ? r->npinned : 64;
        while (cap <= net)
            cap *= 2;
        uint8_t *p = realloc(r->pinned, (size_t)cap);
        if (!p)
            return RT_ENOMEM;
        memset(p + r->npinned, 0, (size_t)(cap - r->npinned));
        r->pinned = p;
        r->npinned = cap;
    }
    if (!r->base_novia[0] && alloc_base(r))
        return RT_ENOMEM;
    r->pinned[net] = 1;
    r->npins++;
    refold_owned(r, net);
    r->cutgen++;
    return 0;
}

int rt_unpin(rt_router *r, int32_t net)
{
    if (!r || net <= 0 || net >= RT_BLOCK)
        return RT_EARG;
    if (!owner_pinned(r, net))
        return 0;
    r->pinned[net] = 0;
    r->npins--;
    refold_owned(r, net);
    r->cutgen++;
    if (!r->npins && !r->nres)
        free_base(r);                       /* hard equals base everywhere again */
    return 0;
}

int rt_pinned(rt_router *r, int32_t net)
{
    return r ? (net > 0 && owner_pinned(r, net)) : RT_EARG;
}

int rt_has_base(rt_router *r)
{
    return r ? r->base_novia[0] != NULL : RT_EARG;
}

/* ---- reservations ------------------------------------------------------------------ */

static inline int bad_rid(const rt_router *r, int32_t rid)
{
    return !r || rid <= 0 || rid >= r->nextres || r->res[rid].state == RES_FREE;
}

int rt_reserve(rt_router *r, int32_t net)
{
    if (!r || net <= 0 || net >= RT_BLOCK)
        return RT_EARG;
    int32_t rid = r->nextres ? r->nextres : 1;
    if (rid >= INT32_MAX / 2)
        return RT_ENOMEM;
    if (rid >= r->capres) {
        int32_t cap = r->capres ? r->capres : 16;
        while (cap <= rid)
            cap *= 2;
        rt_res *p = realloc(r->res, (size_t)cap * sizeof *p);
        if (!p)
            return RT_ENOMEM;
        memset(p + r->capres, 0, (size_t)(cap - r->capres) * sizeof *p);
        r->res = p;
        r->capres = cap;
    }
    if (!r->base_novia[0] && alloc_base(r))
        return RT_ENOMEM;
    r->res[rid].net = net;
    r->res[rid].state = RES_ACTIVE;
    r->res[rid].cells.n = 0;
    r->nextres = rid + 1;
    r->nres++;
    return rid;
}

/* Reservation rid holds cell idx of value grid g: listed, and folded while active. */
static void res_claim(rt_router *r, int32_t rid, int g, int32_t idx)
{
    rt_res *x = &r->res[rid];
    if (add_node(r, g, idx, -rid, &x->cells) == 0 && x->state == RES_ACTIVE) {
        r->hard[g][idx] = claim_val(r->hard[g][idx], x->net);
        r->val[g][idx] = claim_val(r->val[g][idx], x->net);
    }
}

int rt_res_cells(rt_router *r, int32_t rid, int32_t g, const int32_t *idx, int32_t n)
{
    if (bad_rid(r, rid) || g < 0 || g >= r->ng || n < 0 || (n && !idx))
        return RT_EARG;
    for (int32_t k = 0; k < n; k++)
        if (idx[k] < 0 || idx[k] >= r->nc)
            return RT_EARG;
    for (int32_t k = 0; k < n; k++)
        res_claim(r, rid, g, idx[k]);
    return finish(r);
}

int rt_res_path(rt_router *r, int32_t rid, const int32_t *cells, int32_t n, const int32_t *rad)
{
    if (bad_rid(r, rid) || n < 0 || (n && !cells) || !rad)
        return RT_EARG;
    for (int32_t k = 0; k < n; k++)
        if (cells[k] < 0 || cells[k] >= r->nl * r->nc)
            return RT_EARG;
    for (int lev = 0; lev < r->nlev; lev++)
        if (rad[lev] < 0 || rad[lev] > RT_MAXR)
            return RT_EARG;
    const int32_t nx = r->nx, ny = r->ny;
    for (int32_t k = 0; k < n; k++) {
        int32_t layer = cells[k] / r->nc, idx = cells[k] % r->nc;
        int32_t i = idx % nx, j = idx / nx;
        for (int lev = 0; lev < r->nlev; lev++) {
            int32_t nd;
            const int32_t *d = get_disc(r, rad[lev], &nd);
            if (!d)
                return RT_ENOMEM;
            for (int32_t q = 0; q < nd; q++) {
                int32_t a = i + d[2 * q], b = j + d[2 * q + 1];
                if (a >= 0 && a < nx && b >= 0 && b < ny)
                    res_claim(r, rid, lev * r->nl + layer, b * nx + a);
            }
        }
    }
    return finish(r);
}

int rt_res_rect(rt_router *r, int32_t rid, int32_t layer, int32_t i0, int32_t j0, int32_t i1,
                int32_t j1)
{
    if (bad_rid(r, rid) || layer < 0 || layer >= r->nl)
        return RT_EARG;
    if (i0 < 0) i0 = 0;
    if (j0 < 0) j0 = 0;
    if (i1 > r->nx - 1) i1 = r->nx - 1;
    if (j1 > r->ny - 1) j1 = r->ny - 1;
    for (int lev = 0; lev < r->nlev; lev++)
        for (int32_t j = j0; j <= j1; j++)
            for (int32_t i = i0; i <= i1; i++)
                res_claim(r, rid, lev * r->nl + layer, j * r->nx + i);
    return finish(r);
}

int rt_res_set(rt_router *r, int32_t rid, int32_t state)
{
    if (bad_rid(r, rid) || (state != RES_ACTIVE && state != RES_USED))
        return RT_EARG;
    rt_res *x = &r->res[rid];
    if (x->state == state)
        return 0;
    x->state = state;
    r->nused += state == RES_USED ? 1 : -1;
    refold_cells(r, &x->cells);
    return 0;
}

int rt_res_state(rt_router *r, int32_t rid)
{
    if (!r)
        return RT_EARG;
    return (rid > 0 && rid < r->nextres) ? r->res[rid].state : RES_FREE;
}

int rt_res_count(rt_router *r, int32_t rid)
{
    return bad_rid(r, rid) ? 0 : r->res[rid].cells.n;
}

int rt_release(rt_router *r, int32_t rid)
{
    if (bad_rid(r, rid))
        return RT_EARG;
    rt_res *x = &r->res[rid];
    uint32_t nc = (uint32_t)r->nc;
    for (int32_t e = 0; e < x->cells.n; e++) {      /* out of every cell's list */
        int g = (int)(x->cells.a[e] / nc);
        int32_t *p = &r->head[g][x->cells.a[e] % nc];
        while (*p >= 0) {
            int32_t k = *p;
            if (r->nodes[k].net == -rid) {
                *p = r->nodes[k].next;
                r->nodes[k].next = r->freelist;
                r->freelist = k;
                break;
            }
            p = &r->nodes[k].next;
        }
    }
    if (x->state == RES_USED)
        r->nused--;
    x->state = RES_FREE;
    refold_cells(r, &x->cells);             /* base folded with the owners left */
    free(x->cells.a);
    x->cells.a = NULL;
    x->cells.n = x->cells.cap = 0;
    r->nres--;
    if (!r->nres && !r->npins)
        free_base(r);
    return 0;
}

int rt_res_at(rt_router *r, int32_t g, int32_t idx)
{
    if (!r || g < 0 || g >= r->ng || idx < 0 || idx >= r->nc)
        return RT_EARG;
    for (int32_t k = r->head[g][idx]; k >= 0; k = r->nodes[k].next) {
        int32_t o = r->nodes[k].net;
        if (o < 0 && r->res[-o].state == RES_ACTIVE)
            return -o;
    }
    return 0;
}

/* The relax ban (searches with relax, while a reservation is used): 1 if cell idx of value
 * grid g is a cell of a used reservation of a net other than net, and that reservation's net
 * owns the cell.  Crossing it would rip that net, whose rip restores the reservation over
 * the path: the rip would be wasted. */
static int res_banned(const rt_router *r, int g, int32_t idx, int32_t net)
{
    const rt_node *nodes = r->nodes;
    for (int32_t k = r->head[g][idx]; k >= 0; k = nodes[k].next) {
        int32_t o = nodes[k].net;
        if (o >= 0 || r->res[-o].state != RES_USED || r->res[-o].net == net)
            continue;
        int32_t n = r->res[-o].net;
        for (int32_t q = r->head[g][idx]; q >= 0; q = nodes[q].next)
            if (nodes[q].net == n)
                return 1;
    }
    return 0;
}

/* rt_snapshot with pinned owners or reservations, before the copy: every cell a pinned net
 * or a reservation holds gets the values its ownership list gives (hard: base folded with
 * the pinned owners; val: hard folded with every live owner).  Returns how many of those
 * (grid, cell) pairs held something else in val or hard (novia or hard_novia): a direct
 * write landed there, which is not supported. */
static int32_t settle_vec(rt_router *r, const rt_vec *v)
{
    int32_t moved = 0;
    uint32_t nc = (uint32_t)r->nc;
    for (int32_t e = 0; e < v->n; e++) {
        int g = (int)(v->a[e] / nc);
        int32_t idx = (int32_t)(v->a[e] % nc);
        if (g < r->ng) {
            int32_t h, x;
            cell_values(r, g, idx, &h, &x);
            if (r->hard[g][idx] != h || r->val[g][idx] != x) {
                moved++;                    /* counted once: the cell now holds h, x */
                r->hard[g][idx] = h;
                r->val[g][idx] = x;
            }
        } else {
            int s = g - r->ng;
            uint8_t h, x;
            cell_novia(r, s, idx, &h, &x);
            if (r->hard_novia[s][idx] != h || r->novia[s][idx] != x) {
                moved++;
                r->hard_novia[s][idx] = h;
                r->novia[s][idx] = x;
            }
        }
    }
    return moved;
}

static int32_t settle_pins(rt_router *r)
{
    int32_t moved = 0;
    for (int32_t o = 1; o < r->npinned && o < r->nowned; o++)
        if (r->pinned[o])
            moved += settle_vec(r, &r->owned[o]);
    for (int32_t rid = 1; rid < r->nextres; rid++)
        if (r->res[rid].state != RES_FREE)
            moved += settle_vec(r, &r->res[rid].cells);
    return moved;
}

/* ---- snapshot / rip-up ---------------------------------------------------- */

/* rt_snapshot with reservations (after settle_pins): every claim becomes permanent, the
 * reservations do not.  The new base is val, except at a reservation's cells, where it is
 * the old base folded with every net that owns the cell.  Used reservations end (their
 * net's copper is permanent now: no rip can restore them); active ones are listed again
 * and folded into hard and val. */
static int snapshot_res(rt_router *r, int32_t moved)
{
    size_t nc = (size_t)r->nc;
    uint32_t unc = (uint32_t)r->nc;
    for (int32_t rid = 1; rid < r->nextres; rid++) {    /* the new base, kept in hard */
        const rt_vec *v = &r->res[rid].cells;
        if (r->res[rid].state == RES_FREE)
            continue;
        for (int32_t e = 0; e < v->n; e++) {
            int g = (int)(v->a[e] / unc);
            int32_t idx = (int32_t)(v->a[e] % unc), x = r->base[g][idx];
            for (int32_t k = r->head[g][idx]; k >= 0; k = r->nodes[k].next)
                if (r->nodes[k].net > 0)
                    x = claim_val(x, r->nodes[k].net);
            r->hard[g][idx] = x;
        }
    }
    for (int g = 0; g < r->ng; g++)
        memcpy(r->base[g], r->val[g], nc * sizeof(int32_t));
    for (int32_t rid = 1; rid < r->nextres; rid++) {
        const rt_vec *v = &r->res[rid].cells;
        if (r->res[rid].state == RES_FREE)
            continue;
        for (int32_t e = 0; e < v->n; e++) {
            int g = (int)(v->a[e] / unc);
            int32_t idx = (int32_t)(v->a[e] % unc);
            r->base[g][idx] = r->hard[g][idx];
        }
    }
    for (int s = 0; s < NUV(r); s++)
        memcpy(r->base_novia[s], r->novia[s], nc);
    for (int g = 0; g < r->ng + NUV(r); g++)
        memset(r->head[g], 0xff, nc * sizeof(int32_t));
    r->nnodes = 0;
    r->freelist = -1;
    for (int32_t k = 0; k < r->nowned; k++)
        r->owned[k].n = 0;
    if (r->npins) {                         /* the pinned nets' claims are permanent now */
        memset(r->pinned, 0, (size_t)r->npinned);
        r->npins = 0;
    }
    for (int32_t rid = 1; rid < r->nextres; rid++) {
        rt_res *x = &r->res[rid];
        if (x->state != RES_USED)
            continue;
        free(x->cells.a);
        x->cells.a = NULL;
        x->cells.n = x->cells.cap = 0;
        x->state = RES_FREE;
        r->nres--;
    }
    r->nused = 0;
    for (int g = 0; g < r->ng; g++) {
        memcpy(r->hard[g], r->base[g], nc * sizeof(int32_t));
        memcpy(r->val[g], r->base[g], nc * sizeof(int32_t));
    }
    for (int s = 0; s < NUV(r); s++) {
        memcpy(r->hard_novia[s], r->base_novia[s], nc);
        memcpy(r->novia[s], r->base_novia[s], nc);
    }
    r->snapped = 1;
    for (int32_t rid = 1; rid < r->nextres; rid++) {    /* the active ones, listed again */
        rt_res *x = &r->res[rid];
        if (x->state != RES_ACTIVE)
            continue;
        for (int32_t e = 0; e < x->cells.n; e++) {
            int g = (int)(x->cells.a[e] / unc);
            int32_t idx = (int32_t)(x->cells.a[e] % unc);
            if (add_node(r, g, idx, -rid, NULL) == 0) {
                r->hard[g][idx] = claim_val(r->hard[g][idx], x->net);
                r->val[g][idx] = claim_val(r->val[g][idx], x->net);
            }
        }
    }
    if (!r->nres)
        free_base(r);
    if (r->oom) {
        r->oom = 0;
        return RT_ENOMEM;
    }
    return moved;
}

int rt_snapshot(rt_router *r)
{
    size_t nc = (size_t)r->nc;
    int32_t moved = (r->npins || r->nres) ? settle_pins(r) : 0;
    r->cutgen++;
    if (r->nres)
        return snapshot_res(r, moved);
    for (int g = 0; g < r->ng; g++)
        memcpy(r->hard[g], r->val[g], nc * sizeof(int32_t));
    for (int s = 0; s < NUV(r); s++)
        memcpy(r->hard_novia[s], r->novia[s], nc);
    for (int g = 0; g < r->ng + NUV(r); g++)
        memset(r->head[g], 0xff, nc * sizeof(int32_t));
    r->nnodes = 0;
    r->freelist = -1;
    for (int32_t k = 0; k < r->nowned; k++)
        r->owned[k].n = 0;
    r->snapped = 1;
    if (r->npins) {                         /* the pinned owners' claims are permanent now */
        memset(r->pinned, 0, (size_t)r->npinned);
        r->npins = 0;
        free_base(r);
    }
    return moved;
}

int rt_rip(rt_router *r, int32_t net)
{
    if (r->npins && net > 0 && owner_pinned(r, net))
        return RT_ESTATE;                   /* a pinned owner is never ripped */
    r->cutgen++;                            /* a cut plane may change */
    rt_vec *v = (net > 0 && net < r->nowned) ? &r->owned[net] : NULL;
    if (!v)
        return 0;
    uint32_t nc = (uint32_t)r->nc;
    for (int32_t e = 0; e < v->n; e++) {
        uint32_t code = v->a[e];
        int g = (int)(code / nc);
        int32_t idx = (int32_t)(code % nc);
        int32_t *p = &r->head[g][idx];
        while (*p >= 0) {
            int32_t k = *p;
            if (r->nodes[k].net == net) {
                *p = r->nodes[k].next;
                r->nodes[k].next = r->freelist;
                r->freelist = k;
                break;
            }
            p = &r->nodes[k].next;
        }
        if (g < r->ng) {
            int32_t x = r->hard[g][idx];
            for (int32_t k = r->head[g][idx]; k >= 0; k = r->nodes[k].next) {
                int32_t o = r->nodes[k].net;
                if (o < 0) {                /* a reservation: its net while active */
                    if (r->res[-o].state != RES_ACTIVE)
                        continue;
                    o = r->res[-o].net;
                }
                x = claim_val(x, o);
            }
            r->val[g][idx] = x;
        } else {
            int s = g - r->ng;
            r->novia[s][idx] = (uint8_t)(r->hard_novia[s][idx] || r->head[g][idx] >= 0);
        }
    }
    int32_t n = v->n;
    v->n = 0;
    if (v->cap > 65536) {                   /* do not keep huge buffers for ripped nets */
        free(v->a);
        v->a = NULL;
        v->cap = 0;
    }
    return n;
}

int rt_owned_count(rt_router *r, int32_t net)
{
    return (net > 0 && net < r->nowned) ? r->owned[net].n : 0;
}

int rt_owners(rt_router *r, int32_t level, const int32_t *cells, int32_t n, int32_t *out,
              int32_t cap)
{
    if (level < 0 || level >= r->nlev)
        return RT_EARG;
    int32_t cnt = 0;
    for (int32_t c = 0; c < n; c++) {
        int32_t code = cells[c];
        if (code < 0 || code >= r->nl * r->nc)
            return RT_EARG;
        int32_t layer = code / r->nc, idx = code % r->nc;
        for (int32_t k = r->head[level * r->nl + layer][idx]; k >= 0; k = r->nodes[k].next) {
            int32_t net = r->nodes[k].net, seen = 0;
            if (net < 0)
                continue;                   /* a reservation, not a net's claim */
            for (int32_t q = 0; q < cnt && q < cap; q++)
                if (out[q] == net) {
                    seen = 1;
                    break;
                }
            if (!seen) {
                if (cnt < cap)
                    out[cnt] = net;
                cnt++;
            }
        }
    }
    return cnt;
}

int rt_path_free(rt_router *r, int32_t level, const int32_t *cells, int32_t n, int32_t net)
{
    if (level < 0 || level >= r->nlev)
        return RT_EARG;
    for (int32_t c = 0; c < n; c++) {
        int32_t code = cells[c];
        if (code < 0 || code >= r->nl * r->nc)
            return RT_EARG;
        int32_t layer = code / r->nc, idx = code % r->nc;
        int32_t v = r->val[level * r->nl + layer][idx];
        if (v != 0 && v != net)
            return 0;
    }
    return 1;
}

/* rt_search (2 layers): level 1 is grids 2 and 3 */
static inline int via_ok(const rt_router *r, int32_t idx, int32_t net)
{
    if (r->novia[0][idx])
        return 0;
    int32_t a = r->val[2][idx], b = r->val[3][idx];
    return (a == 0 || a == net) && (b == 0 || b == net);
}

/* Any number of layers: vg[layer] = the via level's grid of each layer, nv = the no-via
 * plane the via checks (non-zero: no via). */
static inline int via_ok_n(const uint8_t *nv, const int32_t *const *vg, int32_t nl,
                           int32_t idx, int32_t net)
{
    if (nv[idx])
        return 0;
    for (int32_t l = 0; l < nl; l++) {
        int32_t v = vg[l][idx];
        if (v != 0 && v != net)
            return 0;
    }
    return 1;
}

int rt_via_ok_nv(rt_router *r, int32_t idx, int32_t net, int32_t via_level, int32_t plane)
{
    if (idx < 0 || idx >= r->nc || via_level < 0 || via_level >= r->nlev || plane < 0 ||
        plane >= r->nnv)
        return RT_EARG;
    return via_ok_n(r->novia[plane], (const int32_t *const *)&r->val[via_level * r->nl], r->nl,
                    idx, net);
}

int rt_via_ok_ml(rt_router *r, int32_t idx, int32_t net, int32_t via_level)
{
    return rt_via_ok_nv(r, idx, net, via_level, 0);
}

int rt_via_ok(rt_router *r, int32_t idx, int32_t net)
{
    return rt_via_ok_ml(r, idx, net, 1);
}

/* ---- planes: cut planes, the split check, links masks ------------------------------ */

static inline int bad_cut(const rt_router *r, int32_t p)
{
    return !r || p < 0 || p >= r->ncut;
}

int rt_cut_disc(rt_router *r, int32_t net, int32_t p, int32_t i, int32_t j, int32_t rad)
{
    if (bad_cut(r, p))
        return RT_EARG;
    r->cutgen++;
    int e = disc_claim(r, net, r->ng + r->nnv + p, i, j, rad);
    return e ? e : finish(r);
}

int rt_cut_path(rt_router *r, int32_t net, int32_t p, int32_t layer, const int32_t *cells,
                int32_t n, int32_t rad)
{
    if (bad_cut(r, p) || layer < 0 || layer >= r->nl || n < 0 || (n && !cells))
        return RT_EARG;
    for (int32_t k = 0; k < n; k++)
        if (cells[k] < 0 || cells[k] >= r->nl * r->nc)
            return RT_EARG;
    r->cutgen++;
    for (int32_t k = 0; k < n; k++) {
        if (cells[k] / r->nc != layer)
            continue;
        int32_t idx = cells[k] % r->nc;
        int e = disc_claim(r, net, r->ng + r->nnv + p, idx % r->nx, idx / r->nx, rad);
        if (e)
            return e;
    }
    return finish(r);
}

int rt_cut_rect(rt_router *r, int32_t p, int32_t i0, int32_t j0, int32_t i1, int32_t j1)
{
    if (bad_cut(r, p))
        return RT_EARG;
    if (i0 < 0) i0 = 0;
    if (j0 < 0) j0 = 0;
    if (i1 > r->nx - 1) i1 = r->nx - 1;
    if (j1 > r->ny - 1) j1 = r->ny - 1;
    r->cutgen++;
    for (int32_t j = j0; j <= j1; j++)
        for (int32_t i = i0; i <= i1; i++)
            perm_claim(r, r->ng + r->nnv + p, j * r->nx + i, 1);
    return 0;
}

/* ---- fixed copper: claims and centre-line writes on cell lists ------------------- */

static int bad_cells(const rt_router *r, int32_t g, const int32_t *idx, int32_t n)
{
    if (!r || g < 0 || g >= r->ng + NUV(r) || n < 0 || (n && !idx))
        return 1;
    for (int32_t k = 0; k < n; k++)
        if (idx[k] < 0 || idx[k] >= r->nc)
            return 1;
    return 0;
}

int rt_claim_cells(rt_router *r, int32_t net, int32_t g, const int32_t *idx, int32_t n)
{
    if (bad_cells(r, g, idx, n))
        return RT_EARG;
    if (g >= r->ng + r->nnv)
        r->cutgen++;                        /* a cut plane changes */
    for (int32_t k = 0; k < n; k++)
        perm_claim(r, g, idx[k], g < r->ng ? net : 1);
    return 0;
}

int rt_set_cells(rt_router *r, int32_t net, int32_t g, const int32_t *idx, int32_t n)
{
    if (bad_cells(r, g, idx, n) || g >= r->ng)
        return RT_EARG;
    for (int32_t k = 0; k < n; k++) {
        int32_t c = idx[k];
        if (r->base_novia[0]) {             /* pins exist: the base holds it, the rest folds */
            r->base[g][c] = net;
            cell_values(r, g, c, &r->hard[g][c], &r->val[g][c]);
        } else {                            /* as rt_rip folds val from hard */
            int32_t x = net;
            r->hard[g][c] = net;
            for (int32_t q = r->head[g][c]; q >= 0; q = r->nodes[q].next)
                x = claim_val(x, owner_net(r, r->nodes[q].net));
            r->val[g][c] = x;
        }
    }
    return 0;
}

int rt_set_plane(rt_router *r, int32_t p, const uint8_t *outline, int32_t lo2, int32_t hi2)
{
    if (bad_cut(r, p) || lo2 < 0 || hi2 < lo2 || (hi2 && !lo2) || hi2 > RT_MAXNECK2 ||
        hi2 - lo2 >= RT_MAXNECKLEV)
        return RT_EARG;
    if (!r->outline[p] && !(r->outline[p] = malloc((size_t)r->nc)))
        return RT_ENOMEM;
    int32_t *lev = NULL;
    if (hi2 && !(lev = malloc(3 * (size_t)(hi2 - lo2 + 1) * sizeof(int32_t))))
        return RT_ENOMEM;
    if (outline)
        memcpy(r->outline[p], outline, (size_t)r->nc);
    else
        memset(r->outline[p], 1, (size_t)r->nc);
    free(r->pc_lev[p]);
    r->pc_lev[p] = lev;
    r->nlo2[p] = lo2;
    r->nhi2[p] = hi2;
    r->cutgen++;
    return 0;
}

static int plane_scratch(rt_router *r)
{
    if (r->sp_set)
        return 0;
    size_t nc = (size_t)r->nc, side = (size_t)(r->nx > r->ny ? r->nx : r->ny);
    r->sp_set = malloc(nc);
    r->sp_feat = malloc(nc);
    r->sp_d = malloc(nc * sizeof(int32_t));
    r->sp_stack = malloc(nc * sizeof(int32_t));
    r->sp_vmark = calloc(nc, sizeof(uint32_t));
    r->sp_v = malloc(side * sizeof(int32_t));
    r->sp_f = malloc(side * sizeof(int32_t));
    r->sp_uf = malloc(nc * sizeof(int32_t));
    r->sp_z = malloc((side + 1) * sizeof(double));
    r->sp_vgen = 0;
    if (r->sp_set && r->sp_feat && r->sp_d && r->sp_stack && r->sp_vmark && r->sp_v && r->sp_f &&
        r->sp_uf && r->sp_z)
        return 0;
    free(r->sp_set);
    free(r->sp_feat);
    free(r->sp_d);
    free(r->sp_stack);
    free(r->sp_vmark);
    free(r->sp_v);
    free(r->sp_f);
    free(r->sp_uf);
    free(r->sp_z);
    r->sp_set = r->sp_feat = NULL;
    r->sp_d = r->sp_stack = r->sp_v = r->sp_f = r->sp_uf = NULL;
    r->sp_vmark = NULL;
    r->sp_z = NULL;
    return -1;
}

/* Squared Euclidean distance in cells from each cell of the box [i0, i1] x [j0, j1] to the
 * nearest cell of the box with feat != 0, written to d[idx] (grid indices); with border,
 * every cell outside the box is a feature too.  No feature at all: RT_DINF.  Separable
 * (Felzenszwalb and Huttenlocher): a pass along each column, then the lower envelope of
 * parabolas along each row; O(box). */
#define RT_DINF 0x3FFFFFFF
static void edt_box(rt_router *r, const uint8_t *feat, int border, int32_t i0, int32_t j0,
                    int32_t i1, int32_t j1, int32_t *d)
{
    const int32_t nx = r->nx, w = i1 - i0 + 1;
    const int32_t big = 2 * RT_MAXSIDE + 4;     /* beyond any distance inside the grid */
    for (int32_t i = i0; i <= i1; i++) {        /* columns: distance, not squared */
        int32_t g = border ? 0 : big;
        for (int32_t j = j0; j <= j1; j++) {
            int32_t idx = j * nx + i;
            g = feat[idx] ? 0 : (g < big ? g + 1 : big);
            d[idx] = g;
        }
        g = border ? 0 : big;
        for (int32_t j = j1; j >= j0; j--) {
            int32_t idx = j * nx + i;
            g = feat[idx] ? 0 : (g < big ? g + 1 : big);
            if (g < d[idx])
                d[idx] = g;
        }
    }
    int32_t *v = r->sp_v, *f = r->sp_f;
    double *z = r->sp_z;
    for (int32_t j = j0; j <= j1; j++) {
        int32_t *row = d + (size_t)j * nx + i0;
        int32_t k = -1;
        for (int32_t x = 0; x < w; x++) {
            f[x] = row[x] >= big ? RT_DINF : row[x] * row[x];
            if (f[x] >= RT_DINF)
                continue;
            if (k < 0) {
                k = 0;
                v[0] = x;
                z[0] = -1e300;
                z[1] = 1e300;
                continue;
            }
            double s;
            for (;;) {                          /* z[0] = -inf: k stays >= 0 */
                int32_t q = v[k];
                s = ((double)f[x] + (double)x * x - (double)f[q] - (double)q * q) /
                    (2.0 * (x - q));
                if (s > z[k])
                    break;
                k--;
            }
            k++;
            v[k] = x;
            z[k] = s;
            z[k + 1] = 1e300;
        }
        for (int32_t x = 0, kk = 0; x < w; x++) {
            int32_t val = RT_DINF;
            if (k >= 0) {
                while (z[kk + 1] < x)
                    kk++;
                int32_t dx = x - v[kk];
                val = dx * dx + f[v[kk]];
            }
            if (border) {
                int32_t a = (x + 1) * (x + 1), b = (w - x) * (w - x);
                if (a < val)
                    val = a;
                if (b < val)
                    val = b;
            }
            row[x] = val;
        }
    }
}

/* Number of 4-connected components of the cells with set[idx] != 0. */
static int32_t components(rt_router *r, const uint8_t *set)
{
    const int32_t nc = r->nc, nx = r->nx;
    if (++r->sp_vgen == 0) {
        memset(r->sp_vmark, 0, (size_t)nc * sizeof(uint32_t));
        r->sp_vgen = 1;
    }
    const uint32_t gen = r->sp_vgen;
    uint32_t *vm = r->sp_vmark;
    int32_t *st = r->sp_stack, count = 0;
    for (int32_t s = 0; s < nc; s++) {
        if (!set[s] || vm[s] == gen)
            continue;
        count++;
        int32_t top = 0;
        st[top++] = s;
        vm[s] = gen;
        while (top) {
            int32_t c = st[--top], i = c % nx;
            if (i > 0 && set[c - 1] && vm[c - 1] != gen) {
                vm[c - 1] = gen;
                st[top++] = c - 1;
            }
            if (i < nx - 1 && set[c + 1] && vm[c + 1] != gen) {
                vm[c + 1] = gen;
                st[top++] = c + 1;
            }
            if (c >= nx && set[c - nx] && vm[c - nx] != gen) {
                vm[c - nx] = gen;
                st[top++] = c - nx;
            }
            if (c + nx < nc && set[c + nx] && vm[c + nx] != gen) {
                vm[c + nx] = gen;
                st[top++] = c + nx;
            }
        }
    }
    return count;
}

static inline int32_t uf_find(int32_t *uf, int32_t c)
{
    while (uf[c] != c) {
        uf[c] = uf[uf[c]];                  /* path halving */
        c = uf[c];
    }
    return c;
}

/* A plane cell c joins the cells taken so far (uf[c] >= 0: taken): the number of pieces
 * goes up by one, and down by one for each piece it joins to another. */
static int32_t uf_take(const rt_router *r, int32_t *uf, int32_t c, int32_t pieces)
{
    const int32_t nx = r->nx, nc = r->nc, i = c % nx;
    uf[c] = c;
    pieces++;
    int32_t nb[4], m = 0;
    if (i > 0) nb[m++] = c - 1;
    if (i < nx - 1) nb[m++] = c + 1;
    if (c >= nx) nb[m++] = c - nx;
    if (c + nx < nc) nb[m++] = c + nx;
    for (int32_t k = 0; k < m; k++) {
        if (uf[nb[k]] < 0)
            continue;
        int32_t a = uf_find(uf, c), b = uf_find(uf, nb[k]);
        if (a != b) {
            uf[b] = a;
            pieces--;
        }
    }
    return pieces;
}

/* Raw piece count of the plane cells set, and the neck test (rt_plane_split): with levels,
 * lev[k] = the pieces of the plane cells at squared distance >= hi2 - k (in cells) from every
 * cell that is not a plane cell (the grid's outside included), k = 0 .. hi2 - lo2, and er =
 * the largest of them; without, er = raw.  One exact Euclidean distance transform, then one
 * union-find pass that takes the cells from the highest level down: O(nc). */
static void plane_counts(rt_router *r, int32_t p, const uint8_t *set, int32_t *raw, int32_t *er,
                         int32_t *lev)
{
    const int32_t nc = r->nc, lo2 = r->nlo2[p], hi2 = r->nhi2[p];
    *raw = components(r, set);
    if (!hi2) {
        *er = *raw;
        return;
    }
    uint8_t *feat = r->sp_feat;
    int32_t *d = r->sp_d, *uf = r->sp_uf, *order = r->sp_stack;
    for (int32_t k = 0; k < nc; k++)
        feat[k] = !set[k];
    edt_box(r, feat, 1, 0, 0, r->nx - 1, r->ny - 1, d);
    const int32_t K = hi2 - lo2 + 1;
    /* the band cells (lo2 <= d < hi2), sorted by level with a counting sort; start[k] for
     * level hi2 - k is kept in lev[] until the pass overwrites it */
    for (int32_t k = 0; k < K; k++)
        lev[k] = 0;
    for (int32_t c = 0; c < nc; c++)
        if (set[c] && d[c] >= lo2 && d[c] < hi2)
            lev[hi2 - d[c]]++;
    int32_t at = 0;
    for (int32_t k = 1; k < K; k++) {       /* lev[k] = start of level k in order[] */
        int32_t n = lev[k];
        lev[k] = at;
        at += n;
    }
    for (int32_t c = 0; c < nc; c++)
        if (set[c] && d[c] >= lo2 && d[c] < hi2)
            order[lev[hi2 - d[c]]++] = c;   /* lev[k] ends at the end of level k */
    memset(uf, 0xff, (size_t)nc * sizeof(int32_t));
    int32_t pieces = 0, most = 0, q = 0;
    for (int32_t c = 0; c < nc; c++)
        if (set[c] && d[c] >= hi2)
            pieces = uf_take(r, uf, c, pieces);
    for (int32_t k = 0; k < K; k++) {
        if (k) {
            int32_t end = lev[k];           /* the end of level k (set by the fill above) */
            for (; q < end; q++)
                pieces = uf_take(r, uf, order[q], pieces);
        }
        lev[k] = pieces;
        if (pieces > most)
            most = pieces;
    }
    *er = most;
}

/* The plane cells of cut plane p: inside the outline and not cut. */
static void plane_set(const rt_router *r, int32_t p, uint8_t *set)
{
    const uint8_t *o = r->outline[p], *cut = r->novia[r->nnv + p];
    for (int32_t k = 0; k < r->nc; k++)
        set[k] = (uint8_t)(o[k] && !cut[k]);
}

/* Clears the discs k0 .. k1 - 1 (radius rad[k] around cell idx[k]) from the cells set;
 * returns the number of cells cleared, or -1 without memory. */
static int32_t clear_discs(rt_router *r, uint8_t *set, const int32_t *idx, const int32_t *rad,
                           int32_t k0, int32_t k1)
{
    int32_t removed = 0;
    const int32_t nx = r->nx, ny = r->ny;
    for (int32_t k = k0; k < k1; k++) {
        int32_t nd;
        const int32_t *dd = get_disc(r, rad[k], &nd);
        if (!dd)
            return -1;
        int32_t i = idx[k] % nx, j = idx[k] / nx;
        for (int32_t q = 0; q < nd; q++) {
            int32_t a = i + dd[2 * q], b = j + dd[2 * q + 1];
            if (a >= 0 && a < nx && b >= 0 && b < ny && set[b * nx + a]) {
                set[b * nx + a] = 0;
                removed++;
            }
        }
    }
    return removed;
}

int rt_plane_split(rt_router *r, int32_t p, const int32_t *idx, const int32_t *rad, int32_t n,
                   int32_t nbase, int32_t *out)
{
    if (bad_cut(r, p) || !r->outline[p] || n < 0 || (n && (!idx || !rad)) || !out ||
        nbase < 0 || nbase > n)
        return RT_EARG;
    for (int32_t k = 0; k < n; k++)
        if (idx[k] < 0 || idx[k] >= r->nc || rad[k] < 0 || rad[k] > RT_MAXR)
            return RT_EARG;
    if (plane_scratch(r))
        return RT_ENOMEM;
    uint8_t *set = r->sp_set;
    plane_set(r, p, set);
    const int32_t K = r->nhi2[p] ? r->nhi2[p] - r->nlo2[p] + 1 : 0;
    /* pc_lev[p]: [0, K) the cached counts now, [K, 2K) with the base, [2K, 3K) with all */
    int32_t *now = r->pc_lev[p], *with = now ? now + 2 * K : NULL;
    if (r->pc_gen[p] != r->cutgen + 1) {    /* + 1: 0 is "never counted" */
        plane_counts(r, p, set, &r->pc_raw[p], &r->pc_er[p], now);
        r->pc_gen[p] = r->cutgen + 1;
    }
    out[0] = r->pc_raw[p];
    out[1] = r->pc_er[p];
    int32_t removed = clear_discs(r, set, idx, rad, 0, nbase);
    if (removed < 0)
        return RT_ENOMEM;
    if (removed) {                          /* the base: counted, not cached */
        now = now ? now + K : NULL;
        plane_counts(r, p, set, &out[0], &out[1], now);
    }
    removed = clear_discs(r, set, idx, rad, nbase, n);
    if (removed < 0)
        return RT_ENOMEM;
    if (!removed) {
        out[2] = out[0];
        out[3] = out[1];
        return 0;
    }
    plane_counts(r, p, set, &out[2], &out[3], with);
    if (out[2] > out[0])
        return 1;
    for (int32_t k = 0; k < K; k++)
        if (with[k] > now[k])
            return 1;
    return 0;
}

int rt_set_links_area(rt_router *r, int32_t layer, const uint8_t *area, int32_t r2)
{
    if (!r || layer < 0 || layer >= r->nl || r2 < 0)
        return RT_EARG;
    size_t nc = (size_t)r->nc;
    if (!r->larea[layer]) {
        r->larea[layer] = malloc(nc);
        r->lmask[layer] = calloc(nc, 1);
        if (!r->larea[layer] || !r->lmask[layer]) {
            free(r->larea[layer]);
            free(r->lmask[layer]);
            r->larea[layer] = r->lmask[layer] = NULL;
            return RT_ENOMEM;
        }
    }
    if (area)
        memcpy(r->larea[layer], area, nc);
    else
        memset(r->larea[layer], 1, nc);
    r->lr2[layer] = r2;
    return 0;
}

/* out = the links mask of layer for the seed cells: inside the layer's area and within the
 * squared link radius of a seed (exact Euclidean distance, one bounded pass over the seeds'
 * box grown by the radius). */
static int links_mask(rt_router *r, int32_t layer, const int32_t *seed, int32_t n, uint8_t *out)
{
    const int32_t nx = r->nx, ny = r->ny, r2 = r->lr2[layer];
    memset(out, 0, (size_t)r->nc);
    if (!n)
        return 0;
    if (plane_scratch(r))
        return RT_ENOMEM;
    int32_t R = 0;
    while ((int64_t)(R + 1) * (R + 1) <= r2 && R < 2 * RT_MAXSIDE)
        R++;
    int32_t mi = nx, mj = ny, xi = -1, xj = -1;
    for (int32_t k = 0; k < n; k++) {
        int32_t i = seed[k] % nx, j = seed[k] / nx;
        if (i < mi) mi = i;
        if (i > xi) xi = i;
        if (j < mj) mj = j;
        if (j > xj) xj = j;
    }
    int32_t i0 = mi - R < 0 ? 0 : mi - R, j0 = mj - R < 0 ? 0 : mj - R;
    int32_t i1 = xi + R > nx - 1 ? nx - 1 : xi + R, j1 = xj + R > ny - 1 ? ny - 1 : xj + R;
    uint8_t *feat = r->sp_feat;
    for (int32_t j = j0; j <= j1; j++)
        memset(feat + (size_t)j * nx + i0, 0, (size_t)(i1 - i0 + 1));
    for (int32_t k = 0; k < n; k++)
        feat[seed[k]] = 1;
    int32_t *d = r->sp_d;
    edt_box(r, feat, 0, i0, j0, i1, j1, d);
    const uint8_t *area = r->larea[layer];
    for (int32_t j = j0; j <= j1; j++)
        for (int32_t i = i0; i <= i1; i++) {
            int32_t c = j * nx + i;
            out[c] = (uint8_t)(area[c] && d[c] <= r2);
        }
    return 0;
}

int rt_links_mask(rt_router *r, int32_t layer, const int32_t *seed, int32_t n, uint8_t *out)
{
    if (!r || layer < 0 || layer >= r->nl || !r->larea[layer] || n < 0 || (n && !seed) || !out)
        return RT_EARG;
    for (int32_t k = 0; k < n; k++)
        if (seed[k] < 0 || seed[k] >= r->nc)
            return RT_EARG;
    return links_mask(r, layer, seed, n, out);
}

/* ---- search ----------------------------------------------------------------- */

/* Priority queue of 128-bit keys f << 96 | d << 64 | ord << 32 | sid, popped in
 * increasing key order.  (f, d, ord) is unique per entry, so sid never decides
 * the order and any correct priority queue pops exactly the reference's
 * heapq sequence.
 *
 * Layout: one binary min-heap per f value (bucket[f]), plus a cursor at the
 * lowest possibly non-empty f.  A* pops f in (nearly) increasing order and
 * very many entries share an f, so each heap is shallow.  A push below the
 * cursor (possible with an inconsistent heuristic) just moves the cursor
 * back, so the order is exact for any costs.  Entries with f >= RT_FBUCKETS
 * (only with huge cost constants) go to one overflow binary heap that is
 * popped once the buckets are empty. */
#define RT_FBUCKETS (1u << 20)
static int bucket_reserve(rt_router *r, uint32_t f)
{
    uint32_t cap = r->nbk ? r->nbk : 4096;
    while (cap <= f)
        cap *= 2;
    rt_bucket *b = realloc(r->bk, (size_t)cap * sizeof *b);
    if (!b)
        return -1;
    memset(b + r->nbk, 0, (size_t)(cap - r->nbk) * sizeof *b);
    r->bk = b;
    r->nbk = cap;
    return 0;
}

static int heap_push(rt_key **ha, uint32_t *n, uint32_t *capp, rt_key x)
{
    if (*n == *capp) {
        uint32_t cap = *capp ? *capp * 2 : 64;
        rt_key *a = realloc(*ha, (size_t)cap * sizeof *a);
        if (!a)
            return -1;
        *ha = a;
        *capp = cap;
    }
    rt_key *h = *ha;
    size_t i = (*n)++;
    while (i > 0) {
        size_t p = (i - 1) >> 1;
        if (!KEY_LT(x, h[p]))
            break;
        h[i] = h[p];
        i = p;
    }
    h[i] = x;
    return 0;
}

static rt_key heap_pop(rt_key *h, uint32_t *np)
{
    rt_key top = h[0];
    size_t n = --*np;
    if (n == 0)
        return top;
    /* Floyd's variant: move the hole to a leaf along the smaller children
     * (branch-free choice), then sift the last element up from there */
    rt_key last = h[n];
    size_t i = 0;
    for (;;) {
        size_t c = 2 * i + 1;
        if (c >= n)
            break;
        if (c + 1 < n)
            c += (size_t)KEY_LT(h[c + 1], h[c]);
        h[i] = h[c];
        i = c;
    }
    while (i > 0) {
        size_t p = (i - 1) >> 1;
        if (!KEY_LT(last, h[p]))
            break;
        h[i] = h[p];
        i = p;
    }
    h[i] = last;
    return top;
}

static int hpush(rt_router *r, rt_key x)
{
    uint32_t f = KEY_F(x);
    int e;
    if (f < RT_FBUCKETS) {
        if (f >= r->nbk && bucket_reserve(r, f))
            return -1;
        rt_bucket *bk = &r->bk[f];
        e = heap_push(&bk->a, &bk->n, &bk->cap, x);
        if (!e) {
            if (f < r->bcur)
                r->bcur = f;
            if (f > r->bmax)
                r->bmax = f;
            r->nb++;
        }
    } else {
        e = heap_push(&r->ov, &r->nov, &r->capov, x);
    }
    if (e)
        return -1;
    r->hn++;
    r->stat_push++;
    if (r->hn > (size_t)r->stat_maxheap)
        r->stat_maxheap = (int64_t)r->hn;
    return 0;
}

/* Caller guarantees r->hn > 0.  Every bucket key is below every overflow key. */
static rt_key hpop(rt_router *r)
{
    r->hn--;
    r->stat_pop++;
    if (r->nb == 0)
        return heap_pop(r->ov, &r->nov);
    while (r->bk[r->bcur].n == 0)
        r->bcur++;
    r->nb--;
    return heap_pop(r->bk[r->bcur].a, &r->bk[r->bcur].n);
}

/* Empty the queue (buckets keep their memory). */
static void hclear(rt_router *r)
{
    for (uint32_t f = r->bcur; f <= r->bmax && f < r->nbk; f++)
        r->bk[f].n = 0;
    r->hn = r->nb = 0;
    r->nov = 0;
    r->bcur = UINT32_MAX;
    r->bmax = 0;
}

static int grow_touched(rt_router *r)
{
    size_t cap = r->captouched ? r->captouched * 2 : 65536;
    uint32_t *t = realloc(r->touched, cap * sizeof *t);
    if (!t)
        return -1;
    r->touched = t;
    r->captouched = cap;
    return 0;
}

/* dist[] and prevd[] for every state (layer * nc + idx) * K + dir, all unreached. */
static int alloc_states(rt_router *r)
{
    size_t ns = (size_t)r->nc * r->nl * r->K;
    r->dist = malloc(ns * sizeof(int32_t));
    r->prevd = malloc(ns);
    if (!r->dist || !r->prevd) {
        free(r->dist);
        free(r->prevd);
        r->dist = NULL;
        r->prevd = NULL;
        return -1;
    }
    for (size_t k = 0; k < ns; k++)
        r->dist[k] = INT32_MAX;             /* INT32_MAX = not reached */
    return 0;
}

/* tgen wrapped to 0: clear every per-(layer, cell) generation mark, restart at 1. */
static void reset_marks(rt_router *r)
{
    size_t n = (size_t)r->nc * r->nl * sizeof(uint32_t);
    memset(r->tmark, 0, n);
    if (r->bmark)
        memset(r->bmark, 0, n);
    if (r->vbmark)
        memset(r->vbmark, 0, (size_t)r->nc * sizeof(uint32_t));
#ifdef RT_TRACE
    if (r->tr_mark)
        memset(r->tr_mark, 0, n);
#endif
    r->tgen = 1;
}

int rt_search(rt_router *r, int32_t net, const int32_t *src, int32_t nsrc,
              const int32_t *tgt, int32_t ntgt, int32_t wide, int32_t has_goal,
              int32_t gi, int32_t gj, int32_t has_max, int64_t max_cost, int32_t via_goal,
              int32_t relax, int64_t *out_cost, int32_t *out_new_via, int64_t *out_expanded)
{
    const int32_t nc = r->nc, nx = r->nx, ny = r->ny, K = r->K, START = r->nd;
    const int64_t h_max = r->h_max, h_min = r->h_min, h_off = r->h_off;
    r->npath = 0;
    r->last_status = RT_S_EXHAUSTED;
#ifdef RT_TRACE
    r->tr_n = 0;
#endif
    if (!r->legacy)
        return RT_EARG;                     /* rt_search_ml: more than 2 layers, modes, costs */
    if (relax && !r->snapped)
        return RT_ESTATE;
    for (int32_t k = 0; k < ntgt; k++)
        if (tgt[k] < 0 || tgt[k] >= 2 * nc)
            return RT_EARG;
    for (int32_t k = 0; k < nsrc; k++)
        if (src[k] < 0 || src[k] >= 2 * nc)
            return RT_EARG;
    if (!r->dist && alloc_states(r))
        return RT_ENOMEM;
    if (++r->tgen == 0)
        reset_marks(r);
    const uint32_t tgen = r->tgen;
    const uint32_t *tmark = r->tmark;
#ifdef RT_TRACE
    uint32_t *const tr_cell = r->tr_cell, *const tr_mark = r->tr_mark;
    int32_t *const tr_cost = r->tr_cost;
    const int32_t tr_cap = r->tr_cap;
    int32_t tr_n = 0;
#endif
    int32_t *const dist = r->dist;
    uint8_t *const prevd = r->prevd;
    const int lev = wide ? 1 : 0;
    const int32_t *const g[2] = {r->val[lev * 2], r->val[lev * 2 + 1]};
    const int32_t *const hd[2] = {r->hard[lev * 2], r->hard[lev * 2 + 1]};
    const int32_t rip_cost = r->rip_cost, via_cost = r->via_cost;
    const int has_used = relax && r->nused > 0;     /* the relax ban (res_banned) applies */
#define RBAN(layer, idx) (has_used && res_banned(r, lev * 2 + (layer), (idx), net))
    /* local copies: stores into dist[] must not force reloads of these */
    int32_t ddx[RT_MAXDIRS], ddy[RT_MAXDIRS], step2[2][RT_MAXDIRS], turn2[RT_MAXDIRS + 1][RT_MAXDIRS];
    memcpy(ddx, r->dx, sizeof ddx);
    memcpy(ddy, r->dy, sizeof ddy);
    memcpy(step2, r->step, sizeof step2);
    memcpy(turn2, r->turn, sizeof turn2);
    int64_t expanded = 0, found = -1;
    int32_t new_via = 0;
    int rc = 0, stopped = 0;                /* stopped: ended by max_cost, not by an empty queue */

/* reference: max(0, 10 * max(dx, dy) + 4 * min(dx, dy) - 30), or 10 * (dx + dy) - 30 */
#define HEUR(a, b, out)                                                  \
    do {                                                                 \
        if (has_goal) {                                                  \
            int32_t hx_ = (a) - gi, hy_ = (b) - gj;                      \
            if (hx_ < 0) hx_ = -hx_;                                     \
            if (hy_ < 0) hy_ = -hy_;                                     \
            int64_t hv_ = hx_ > hy_ ? h_max * hx_ + h_min * hy_          \
                                    : h_max * hy_ + h_min * hx_;         \
            hv_ -= h_off;                                                \
            (out) = hv_ > 0 ? hv_ : 0;                                   \
        } else {                                                         \
            (out) = 0;                                                   \
        }                                                                \
    } while (0)
/* relax state key to cost nd from direction dr, pushing (f, nd, ord) */
#define RELAX(key, nd, f, ord)                                                \
    do {                                                                      \
        if ((nd) >= INT32_MAX || (f) >= INT32_MAX) {                          \
            rc = RT_ERANGE;                                                   \
            goto done;                                                        \
        }                                                                     \
        if (dist[key] == INT32_MAX) {                                         \
            if (r->ntouched == r->captouched && grow_touched(r)) {            \
                rc = RT_ENOMEM;                                               \
                goto done;                                                    \
            }                                                                 \
            r->touched[r->ntouched++] = (key);                                \
        }                                                                     \
        dist[key] = (int32_t)(nd);                                            \
        if (hpush(r, HKEY((f), (nd), (ord), (key)))) {                        \
            rc = RT_ENOMEM;                                                   \
            goto done;                                                        \
        }                                                                     \
    } while (0)

    for (int32_t k = 0; k < ntgt; k++)
        r->tmark[tgt[k]] = tgen;
    hclear(r);
    r->stat_push = r->stat_pop = r->stat_maxheap = 0;
    for (int32_t k = 0; k < nsrc; k++) {
        int32_t c = src[k];
        int32_t layer = c / nc, idx = c % nc;
        int32_t v = g[layer][idx];
        if (v == 0 || v == net || (relax && (hd[layer][idx] == 0 || hd[layer][idx] == net) &&
                                   !RBAN(layer, idx))) {
            uint32_t sid = (uint32_t)c * K + START;
            if (dist[sid] != INT32_MAX)
                continue;                   /* duplicate source */
            int32_t i = idx % nx, j = idx / nx;
            int64_t h;
            HEUR(i, j, h);
            prevd[sid] = NOPREV;
            RELAX(sid, 0, h, ORD(layer, i, j, START));
        }
    }

    while (r->hn) {
        const rt_key e = hpop(r);
        const int32_t d = (int32_t)KEY_D(e);
        const uint32_t esid = KEY_SID(e);
        if (dist[esid] < d)
            continue;                       /* stale entry */
        expanded++;
        const uint32_t o = KEY_ORD(e);
        const int32_t layer = (int32_t)(o >> 31), j = (int32_t)((o >> 18) & 0x1FFF),
                      i = (int32_t)((o >> 5) & 0x1FFF), dr = (int32_t)(o & 31);
        const int32_t idx = j * nx + i, ls = layer * nc + idx;
#ifdef RT_TRACE
        if (tr_cell && tr_mark[ls] != tgen) {   /* first expansion of (layer, cell) */
            tr_mark[ls] = tgen;
            if (tr_n < tr_cap) {
                tr_cell[tr_n] = (uint32_t)ls;
                if (tr_cost)
                    tr_cost[tr_n] = d;
            }
            tr_n++;
        }
#endif
        const int is_t = tmark[ls] == tgen;
        if (via_goal) {
            if (is_t || via_ok(r, idx, net)) {
                found = esid;
                new_via = !is_t;
                break;
            }
        } else if (is_t) {
            found = esid;
            break;
        }
        if (has_max && d > max_cost) {
            stopped = 1;
            break;
        }
        const int32_t *gl = g[layer], *hl = hd[layer];
        const int32_t *turn = turn2[dr], *step = step2[layer];
        for (int32_t q = 0; q < START; q++) {
            int32_t t = turn[q];
            if (t < 0)
                continue;
            const int32_t a = i + ddx[q], b = j + ddy[q];
            if (a < 0 || a >= nx || b < 0 || b >= ny)
                continue;
            const int32_t n = b * nx + a;
            const int32_t v = gl[n];
            if (v != 0 && v != net) {
                if (!relax)
                    continue;
                const int32_t hv = hl[n];
                if ((hv != 0 && hv != net) || RBAN(layer, n))
                    continue;
                t += rip_cost;
            }
            const int64_t nd = (int64_t)d + step[q] + t;
            const uint32_t key = (uint32_t)(ls + (n - idx)) * (uint32_t)K + (uint32_t)q;
            if (nd >= INT32_MAX) {          /* before the test: INT32_MAX means unreached */
                rc = RT_ERANGE;
                goto done;
            }
            if (nd < dist[key]) {
                int64_t f;
                HEUR(a, b, f);
                f += nd;
                prevd[key] = (uint8_t)dr;
                RELAX(key, nd, f, ORD(layer, a, b, q));
            }
        }
        if (!via_goal && via_ok(r, idx, net)) {
            const int32_t other = 1 - layer;
            const int32_t v = g[other][idx];
            const int fr = v == 0 || v == net;
            if (fr || (relax && (hd[other][idx] == 0 || hd[other][idx] == net) &&
                       !RBAN(other, idx))) {
                const int64_t nd = (int64_t)d + via_cost + (fr ? 0 : rip_cost);
                const uint32_t key = (uint32_t)(other * nc + idx) * (uint32_t)K + (uint32_t)START;
                if (nd >= INT32_MAX) {
                    rc = RT_ERANGE;
                    goto done;
                }
                if (nd < dist[key]) {
                    int64_t f;
                    HEUR(i, j, f);
                    f += nd;
                    prevd[key] = (uint8_t)dr;
                    RELAX(key, nd, f, ORD(other, i, j, START));
                }
            }
        }
    }
#undef HEUR
#undef RELAX
#undef RBAN

done:
#ifdef RT_TRACE
    r->tr_n = tr_n;
#endif
    if (out_expanded)
        *out_expanded = expanded;
    if (rc == 0 && found >= 0) {
        /* walk back: a state with direction q < START came from the cell one step
         * back along q on the same layer, a START state from the other layer */
        int32_t len = 0;
        for (int64_t s = found;;) {
            len++;
            uint8_t p = prevd[s];
            if (p == NOPREV)
                break;
            int64_t ls = s / K, q = s % K;
            int64_t layer = ls / nc, idx = ls % nc;
            if (q < START)
                idx -= ddx[q] + (int64_t)ddy[q] * nx;
            else
                layer = 1 - layer;
            s = (layer * nc + idx) * K + p;
        }
        if (len > r->cappath) {
            int32_t *pp = realloc(r->path, (size_t)len * sizeof *pp);
            if (!pp) {
                rc = RT_ENOMEM;
                len = 0;
            } else {
                r->path = pp;
                r->cappath = len;
            }
        }
        if (len) {
            int32_t k = len;
            for (int64_t s = found;;) {
                r->path[--k] = (int32_t)(s / K);
                uint8_t p = prevd[s];
                if (p == NOPREV)
                    break;
                int64_t ls = s / K, q = s % K;
                int64_t layer = ls / nc, idx = ls % nc;
                if (q < START)
                    idx -= ddx[q] + (int64_t)ddy[q] * nx;
                else
                    layer = 1 - layer;
                s = (layer * nc + idx) * K + p;
            }
            r->npath = len;
            if (out_cost)
                *out_cost = dist[found];
            if (out_new_via)
                *out_new_via = new_via;
        }
    }
    hclear(r);
    for (size_t k = 0; k < r->ntouched; k++)       /* leave dist[] all unreached */
        dist[r->touched[k]] = INT32_MAX;
    r->ntouched = 0;
    if (rc < 0)
        return rc;
    r->last_status = found >= 0 ? RT_S_FOUND : stopped ? RT_S_MAX_COST : RT_S_EXHAUSTED;
    return found >= 0 ? r->npath : 0;
}

/* The general search: any number of layers and levels, layer modes and masks,
 * per-pair via costs, bans, max_expand, no_via.  Its structure is rt_search's,
 * step for step, so that with the legacy settings (gridrouter.h) every result,
 * the expanded-state count and the trace are rt_search's.  Differences:
 *   - key f << 96 | d << 64 | sid << 32 | pos (see the top of this file), the
 *     layer of a popped state is sid / (nc * K);
 *   - prevd = pred_layer << 5 | pred_dir, so the walk back follows a via from any
 *     layer;
 *   - a state may only be on a layer in layer_mask that is not RT_MODE_NONE, and
 *     never on a banned (layer, cell); this holds for sources too;
 *   - a via goes from a state's cell to every other such layer m, at
 *     layer_cost[layer][m], if via_ok on all nl layers at via_level; a query
 *     via_cost >= 0 replaces the base via cost and keeps each pair's extra:
 *     max(0, via_cost + layer_cost[layer][m] - via_base), at most INT32_MAX;
 *   - after the goal and max_cost tests, a search that has expanded max_expand
 *     states stops (RT_S_MAX_EXPAND);
 *   - no_via: no layer change, and via_goal ends only at a target;
 *   - links_mask: a state on such a layer only where its links mask (computed here from
 *     the seeds, links_mask()) is set, sources and via landings included;
 *   - vban: no layer change from a banned cell, and via_goal ends there only at a target. */
int rt_search_ml(rt_router *r, const rt_query *q, rt_result *out)
{
    if (!r || !q)
        return RT_EARG;
    const int32_t nc = r->nc, nx = r->nx, ny = r->ny, K = r->K, START = r->nd, nl = r->nl;
    const uint32_t ncK = (uint32_t)nc * (uint32_t)K;
    const int64_t h_max = r->h_max, h_min = r->h_min, h_off = r->h_off;
    const int32_t net = q->net, has_goal = q->has_goal, gi = q->gi, gj = q->gj;
    const int32_t has_max = q->has_max, via_goal = q->via_goal, relax = q->relax;
    const int32_t no_via = q->no_via;
    const int64_t max_cost = q->max_cost, max_expand = q->max_expand;
    const int32_t *const src = q->src, *const tgt = q->tgt, *const ban = q->ban;
    const int32_t nsrc = q->nsrc, ntgt = q->ntgt, nban = q->nban;
    const int32_t *const vban = q->vban, *const seed = q->seed;
    const int32_t nvban = q->nvban, nseed = q->nseed;
    const uint32_t links = q->links_mask;
    r->npath = 0;
    r->last_status = RT_S_EXHAUSTED;
#ifdef RT_TRACE
    r->tr_n = 0;
#endif
    if (out) {
        out->cost = -1;
        out->expanded = 0;
        out->new_via = 0;
        out->status = RT_S_EXHAUSTED;
        out->npath = 0;
    }
    if (q->level < 0 || q->level >= r->nlev || q->via_level < 0 || q->via_level >= r->nlev ||
        q->via_plane < 0 || q->via_plane >= r->nnv ||
        q->via_cost < -1 || max_expand < 0 || nsrc < 0 || ntgt < 0 || nban < 0 ||
        (nsrc && !src) || (ntgt && !tgt) || (nban && !ban) || nvban < 0 || nseed < 0 ||
        (nvban && !vban) || (nseed && !seed) || (links >> nl))
        return RT_EARG;
    for (int32_t l = 0; l < nl; l++)
        if ((links >> l & 1) && !r->larea[l])
            return RT_EARG;                 /* not a links layer (rt_set_links_area) */
    /* the same checks in the same order as rt_search, then the bans */
    if (relax && !r->snapped)
        return RT_ESTATE;
    for (int32_t k = 0; k < ntgt; k++)
        if (tgt[k] < 0 || tgt[k] >= nl * nc)
            return RT_EARG;
    for (int32_t k = 0; k < nsrc; k++)
        if (src[k] < 0 || src[k] >= nl * nc)
            return RT_EARG;
    for (int32_t k = 0; k < nban; k++)
        if (ban[k] < 0 || ban[k] >= nl * nc)
            return RT_EARG;
    for (int32_t k = 0; k < nvban; k++)
        if (vban[k] < 0 || vban[k] >= nc)
            return RT_EARG;
    for (int32_t k = 0; k < nseed; k++)
        if (seed[k] < 0 || seed[k] >= nc)
            return RT_EARG;
    if (!r->dist && alloc_states(r))
        return RT_ENOMEM;
    if (nban && !r->bmark) {                /* zeroed: tgen is never 0 during a search */
        r->bmark = calloc((size_t)nc * nl, sizeof(uint32_t));
        if (!r->bmark)
            return RT_ENOMEM;
    }
    if (nvban && !r->vbmark) {
        r->vbmark = calloc((size_t)nc, sizeof(uint32_t));
        if (!r->vbmark)
            return RT_ENOMEM;
    }
    /* the links masks: a state on links layer l only where lm[l] is set */
    const uint8_t *lm[RT_MAXL] = {0};
    for (int32_t l = 0; l < nl; l++)
        if (links >> l & 1) {
            int e = links_mask(r, l, seed, nseed, r->lmask[l]);
            if (e)
                return e;
            lm[l] = r->lmask[l];
        }
    if (++r->tgen == 0)
        reset_marks(r);
    const uint32_t tgen = r->tgen;
    const uint32_t *tmark = r->tmark;
    const uint32_t *const bmark = r->bmark, *const vbmark = r->vbmark;
    const int has_ban = nban > 0, has_vban = nvban > 0;
#ifdef RT_TRACE
    uint32_t *const tr_cell = r->tr_cell, *const tr_mark = r->tr_mark;
    int32_t *const tr_cost = r->tr_cost;
    const int32_t tr_cap = r->tr_cap;
    int32_t tr_n = 0;
#endif
    int32_t *const dist = r->dist;
    uint8_t *const prevd = r->prevd;
    const uint32_t lmask = q->layer_mask & r->route_mask;   /* route_mask has no bit >= nl */
    const int32_t *g[RT_MAXL], *hd[RT_MAXL], *vg[RT_MAXL];
    const uint8_t *const nvp = r->novia[q->via_plane];
    for (int32_t l = 0; l < nl; l++) {
        g[l] = r->val[q->level * nl + l];
        hd[l] = r->hard[q->level * nl + l];
        vg[l] = r->val[q->via_level * nl + l];
    }
    const int32_t rip_cost = r->rip_cost;
    const int has_used = relax && r->nused > 0;     /* the relax ban (res_banned) applies */
    const int32_t lvg = q->level * nl;
#define RBAN(layer, idx) (has_used && res_banned(r, lvg + (layer), (idx), net))
    /* local copies: stores into dist[] must not force reloads of these */
    int32_t ddx[RT_MAXDIRS], ddy[RT_MAXDIRS], stepn[RT_MAXL][RT_MAXDIRS],
        turn2[RT_MAXDIRS + 1][RT_MAXDIRS], vcost[RT_MAXL][RT_MAXL];
    memcpy(ddx, r->dx, sizeof ddx);
    memcpy(ddy, r->dy, sizeof ddy);
    memcpy(stepn, r->step, sizeof stepn);
    memcpy(turn2, r->turn, sizeof turn2);
    for (int32_t a = 0; a < nl; a++)
        for (int32_t b = 0; b < nl; b++) {
            int64_t c = r->layer_cost[a][b];
            if (q->via_cost >= 0) {         /* the query's base, each pair's extra kept */
                c += (int64_t)q->via_cost - r->via_base;
                c = c < 0 ? 0 : c > INT32_MAX ? INT32_MAX : c;
            }
            vcost[a][b] = (int32_t)c;
        }
    int64_t expanded = 0, found = -1;
    int32_t new_via = 0;
    int rc = 0, stopped = RT_S_EXHAUSTED;   /* stopped: RT_S_MAX_COST or RT_S_MAX_EXPAND */

/* reference: max(0, 10 * max(dx, dy) + 4 * min(dx, dy) - 30), or 10 * (dx + dy) - 30 */
#define HEUR(a, b, out)                                                  \
    do {                                                                 \
        if (has_goal) {                                                  \
            int32_t hx_ = (a) - gi, hy_ = (b) - gj;                      \
            if (hx_ < 0) hx_ = -hx_;                                     \
            if (hy_ < 0) hy_ = -hy_;                                     \
            int64_t hv_ = hx_ > hy_ ? h_max * hx_ + h_min * hy_          \
                                    : h_max * hy_ + h_min * hx_;         \
            hv_ -= h_off;                                                \
            (out) = hv_ > 0 ? hv_ : 0;                                   \
        } else {                                                         \
            (out) = 0;                                                   \
        }                                                                \
    } while (0)
/* relax state key to cost nd, pushing (f, nd, key, pos) */
#define RELAX(key, nd, f, pos)                                                \
    do {                                                                      \
        if ((nd) >= INT32_MAX || (f) >= INT32_MAX) {                          \
            rc = RT_ERANGE;                                                   \
            goto done;                                                        \
        }                                                                     \
        if (dist[key] == INT32_MAX) {                                         \
            if (r->ntouched == r->captouched && grow_touched(r)) {            \
                rc = RT_ENOMEM;                                               \
                goto done;                                                    \
            }                                                                 \
            r->touched[r->ntouched++] = (key);                                \
        }                                                                     \
        dist[key] = (int32_t)(nd);                                            \
        if (hpush(r, HKEY((f), (nd), (key), (pos)))) {                        \
            rc = RT_ENOMEM;                                                   \
            goto done;                                                        \
        }                                                                     \
    } while (0)
#define BANNED(c) (has_ban && bmark[c] == tgen)
#define MASKED(layer, idx) (lm[layer] && !lm[layer][idx])
#define VBANNED(idx) (has_vban && vbmark[idx] == tgen)

    for (int32_t k = 0; k < ntgt; k++)
        r->tmark[tgt[k]] = tgen;
    for (int32_t k = 0; k < nban; k++)
        r->bmark[ban[k]] = tgen;
    for (int32_t k = 0; k < nvban; k++)
        r->vbmark[vban[k]] = tgen;
    hclear(r);
    r->stat_push = r->stat_pop = r->stat_maxheap = 0;
    for (int32_t k = 0; k < nsrc; k++) {
        int32_t c = src[k];
        int32_t layer = c / nc, idx = c % nc;
        if (!(lmask >> layer & 1) || BANNED(c) || MASKED(layer, idx))
            continue;
        int32_t v = g[layer][idx];
        if (v == 0 || v == net || (relax && (hd[layer][idx] == 0 || hd[layer][idx] == net) &&
                                   !RBAN(layer, idx))) {
            uint32_t sid = (uint32_t)c * K + START;
            if (dist[sid] != INT32_MAX)
                continue;                   /* duplicate source */
            int32_t i = idx % nx, j = idx / nx;
            int64_t h;
            HEUR(i, j, h);
            prevd[sid] = NOPREV;
            RELAX(sid, 0, h, POS(i, j, START));
        }
    }

    while (r->hn) {
        const rt_key e = hpop(r);
        const int32_t d = (int32_t)KEY_D(e);
        const uint32_t esid = KEY_ORD(e);  /* this key holds sid in the ord word */
        if (dist[esid] < d)
            continue;                       /* stale entry */
        expanded++;
        const uint32_t o = KEY_SID(e);      /* and pos in the low word */
        const int32_t layer = (int32_t)(esid / ncK), j = (int32_t)((o >> 18) & 0x1FFF),
                      i = (int32_t)((o >> 5) & 0x1FFF), dr = (int32_t)(o & 31);
        const int32_t idx = j * nx + i, ls = layer * nc + idx;
#ifdef RT_TRACE
        if (tr_cell && tr_mark[ls] != tgen) {   /* first expansion of (layer, cell) */
            tr_mark[ls] = tgen;
            if (tr_n < tr_cap) {
                tr_cell[tr_n] = (uint32_t)ls;
                if (tr_cost)
                    tr_cost[tr_n] = d;
            }
            tr_n++;
        }
#endif
        const int is_t = tmark[ls] == tgen;
        if (via_goal) {
            if (is_t || (!no_via && !VBANNED(idx) && via_ok_n(nvp, vg, nl, idx, net))) {
                found = esid;
                new_via = !is_t;
                break;
            }
        } else if (is_t) {
            found = esid;
            break;
        }
        if (has_max && d > max_cost) {
            stopped = RT_S_MAX_COST;
            break;
        }
        if (max_expand && expanded >= max_expand) {
            stopped = RT_S_MAX_EXPAND;
            break;
        }
        const int32_t *gl = g[layer], *hl = hd[layer];
        const int32_t *turn = turn2[dr], *step = stepn[layer];
        const uint8_t pv = (uint8_t)(layer << 5 | dr);
        const uint8_t *const lml = lm[layer];
        for (int32_t qd = 0; qd < START; qd++) {
            int32_t t = turn[qd];
            if (t < 0)
                continue;
            const int32_t a = i + ddx[qd], b = j + ddy[qd];
            if (a < 0 || a >= nx || b < 0 || b >= ny)
                continue;
            const int32_t n = b * nx + a;
            if (BANNED(ls + (n - idx)) || (lml && !lml[n]))
                continue;
            const int32_t v = gl[n];
            if (v != 0 && v != net) {
                if (!relax)
                    continue;
                const int32_t hv = hl[n];
                if ((hv != 0 && hv != net) || RBAN(layer, n))
                    continue;
                t += rip_cost;
            }
            const int64_t nd = (int64_t)d + step[qd] + t;
            const uint32_t key = (uint32_t)(ls + (n - idx)) * (uint32_t)K + (uint32_t)qd;
            if (nd >= INT32_MAX) {          /* before the test: INT32_MAX means unreached */
                rc = RT_ERANGE;
                goto done;
            }
            if (nd < dist[key]) {
                int64_t f;
                HEUR(a, b, f);
                f += nd;
                prevd[key] = pv;
                RELAX(key, nd, f, POS(a, b, qd));
            }
        }
        if (!via_goal && !no_via && !VBANNED(idx) && via_ok_n(nvp, vg, nl, idx, net)) {
            for (int32_t m = 0; m < nl; m++) {
                if (m == layer || !(lmask >> m & 1) || BANNED(m * nc + idx) || MASKED(m, idx))
                    continue;
                const int32_t v = g[m][idx];
                const int fr = v == 0 || v == net;
                if (fr || (relax && (hd[m][idx] == 0 || hd[m][idx] == net) && !RBAN(m, idx))) {
                    const int64_t nd = (int64_t)d + vcost[layer][m] + (fr ? 0 : rip_cost);
                    const uint32_t key = (uint32_t)(m * nc + idx) * (uint32_t)K + (uint32_t)START;
                    if (nd >= INT32_MAX) {
                        rc = RT_ERANGE;
                        goto done;
                    }
                    if (nd < dist[key]) {
                        int64_t f;
                        HEUR(i, j, f);
                        f += nd;
                        prevd[key] = pv;
                        RELAX(key, nd, f, POS(i, j, START));
                    }
                }
            }
        }
    }
#undef HEUR
#undef RELAX
#undef RBAN
#undef BANNED
#undef MASKED
#undef VBANNED

done:
#ifdef RT_TRACE
    r->tr_n = tr_n;
#endif
    if (out)
        out->expanded = expanded;
    if (rc == 0 && found >= 0) {
        /* walk back: prevd holds the predecessor's layer and direction; a state with
         * direction q < START came from the cell one step back along q, a START
         * state from the same cell */
        int32_t len = 0;
        for (int64_t s = found;;) {
            len++;
            uint8_t p = prevd[s];
            if (p == NOPREV)
                break;
            int64_t ls = s / K, qd = s % K, idx = ls % nc;
            if (qd < START)
                idx -= ddx[qd] + (int64_t)ddy[qd] * nx;
            s = ((int64_t)(p >> 5) * nc + idx) * K + (p & 31);
        }
        if (len > r->cappath) {
            int32_t *pp = realloc(r->path, (size_t)len * sizeof *pp);
            if (!pp) {
                rc = RT_ENOMEM;
                len = 0;
            } else {
                r->path = pp;
                r->cappath = len;
            }
        }
        if (len) {
            int32_t k = len;
            for (int64_t s = found;;) {
                r->path[--k] = (int32_t)(s / K);
                uint8_t p = prevd[s];
                if (p == NOPREV)
                    break;
                int64_t ls = s / K, qd = s % K, idx = ls % nc;
                if (qd < START)
                    idx -= ddx[qd] + (int64_t)ddy[qd] * nx;
                s = ((int64_t)(p >> 5) * nc + idx) * K + (p & 31);
            }
            r->npath = len;
            if (out) {
                out->cost = dist[found];
                out->new_via = new_via;
                out->npath = len;
            }
        }
    }
    hclear(r);
    for (size_t k = 0; k < r->ntouched; k++)       /* leave dist[] all unreached */
        dist[r->touched[k]] = INT32_MAX;
    r->ntouched = 0;
    if (rc < 0)
        return rc;
    r->last_status = found >= 0 ? RT_S_FOUND : stopped;
    if (out)
        out->status = r->last_status;
    return found >= 0 ? r->npath : 0;
}

int rt_last_status(rt_router *r)
{
    return r ? r->last_status : RT_EARG;
}

int rt_get_path(rt_router *r, int32_t *out, int32_t cap)
{
    int32_t n = r->npath < cap ? r->npath : cap;
    memcpy(out, r->path, (size_t)n * sizeof *out);
    return r->npath;
}

void rt_stats(rt_router *r, int64_t *out3)
{
    out3[0] = r->stat_push;
    out3[1] = r->stat_pop;
    out3[2] = r->stat_maxheap;
}
#ifdef RT_TRACE

/* ---- search trace (only with -DRT_TRACE) ------------------------------------ */

int rt_trace(rt_router *r, uint32_t *cells, int32_t *cost, int32_t cap)
{
    if (!r || cap < 0)
        return RT_EARG;
    if (!cells) {                           /* off; tr_mark stays allocated */
        r->tr_cell = NULL;
        r->tr_cost = NULL;
        r->tr_cap = 0;
        return 0;
    }
    if (!r->tr_mark) {                      /* zeroed: tgen is never 0 during a search */
        r->tr_mark = calloc((size_t)r->nc * r->nl, sizeof(uint32_t));
        if (!r->tr_mark)
            return RT_ENOMEM;
    }
    r->tr_cell = cells;
    r->tr_cost = cost;
    r->tr_cap = cap;
    return 0;
}

int32_t rt_trace_count(rt_router *r)
{
    return r ? r->tr_n : RT_EARG;
}
#endif

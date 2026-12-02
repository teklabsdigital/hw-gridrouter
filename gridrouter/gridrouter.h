/*
 * gridrouter.h - PCB maze router core (two layers by default, up to RT_MAXL).
 *
 * The router owns nl * nlev value grids of nx * ny cells plus one novia plane:
 *   value grids  (int32: 0 free, a net number, or RT_BLOCK), one per (level, layer)
 *   novia        (uint8: 1 = a via centre may not go here)
 * Grid number g = level * nl + layer.  The default router (rt_new) has nl = 2
 * layers and nlev = 2 levels: g = level * 2 + layer, level 0 = T (thin track),
 * 1 = W (wide track or via), layer 0 = F.Cu, 1 = B.Cu: T0 T1 W0 W1.  g = nl * nlev
 * (4 by default) is novia in the per-net ownership lists.
 *
 * A router may have more than one novia plane (rt_set_novia_planes, net classes: one per
 * via size): plane s is owner grid g = nl * nlev + s; plane 0 is novia.  Each plane is
 * kept like novia (permanent value, ownership lists, rip, pins).
 *
 * Claims made before rt_snapshot() and every rectangle claim are permanent.
 * After rt_snapshot(), disc / path / via claims by a net 0 < net < RT_BLOCK
 * are also recorded in a per-cell list of owning nets, so rt_rip(net) can
 * remove exactly that net's claims without copying or replaying anything.
 *
 * A cell on a path or in a source / target set is encoded as
 * layer * nc + idx, idx = j * nx + i.
 *
 * Functions returning int return a negative RT_E* code on error.
 */
#ifndef GRIDROUTER_H
#define GRIDROUTER_H

#include <stdint.h>

/* Windows DLLs export only what is marked; elsewhere every function is visible. */
#if defined(_WIN32)
#define RT_API __declspec(dllexport)
#else
#define RT_API
#endif

#define RT_BLOCK (1 << 30)
#define RT_MAXDIRS 16   /* search directions (the reference uses 4 or 8) */
#define RT_MAXSIDE 8192 /* cells per grid side (819 mm at 0.1 mm) */
#define RT_MAXR 255     /* disc radius in cells */
#define RT_MAXL 8       /* layers (rt_new_ml) */
#define RT_MAXLEV 8     /* levels (rt_new_ml) */
#define RT_MAXNV 8      /* no-via planes (rt_set_novia_planes) */
#define RT_MAXNECK2 (2 * RT_MAXSIDE * RT_MAXSIDE) /* a neck test level (rt_set_plane) */
#define RT_MAXNECKLEV 65536 /* levels of one neck test (rt_set_plane) */

#define RT_EARG (-1)    /* bad argument */
#define RT_ENOMEM (-2)  /* out of memory */
#define RT_ERANGE (-3)  /* a path cost overflowed 31 bits */
#define RT_ESTATE (-4)  /* operation not allowed in this state (e.g. relax before snapshot) */

/* Layer modes (rt_new_ml).  RT_MODE_LINKS searches like RT_MODE_ROUTE; a query may restrict
 * its states to the layer's links mask (rt_set_links_area, rt_query.links_mask).  An
 * RT_MODE_NONE layer is never a search state, but vias still claim it and check it. */
#define RT_MODE_ROUTE 0
#define RT_MODE_LINKS 1
#define RT_MODE_NONE 2

typedef struct rt_router rt_router;

/* dx, dy: nd direction vectors.  step: 2 * nd costs (layer 0 row, layer 1 row).
 * turn: (nd + 1) * nd extra costs, row = incoming direction (row nd = start of
 * path / after a via), column = outgoing direction, -1 = forbidden.
 * Heuristic towards a goal cell: max(0, h_max * max(dx,dy) + h_min * min(dx,dy) - h_off).
 * Same as rt_new_ml with nl = 2, nlev = 2, every layer change costing via_cost and
 * both layers RT_MODE_ROUTE. */
RT_API rt_router *rt_new(int32_t nx, int32_t ny, int32_t nd, const int32_t *dx, const int32_t *dy,
                         const int32_t *step, const int32_t *turn, int32_t via_cost, int32_t rip_cost,
                         int32_t h_max, int32_t h_min, int32_t h_off);
/* nl layers (2..RT_MAXL), nlev levels (2..RT_MAXLEV).  step: nl * nd costs, one row
 * per layer.  layer_cost: nl * nl, [from * nl + to] = cost of a via from layer from
 * to layer to (the diagonal is not used).  mode: nl RT_MODE_* values.  NULL if an
 * argument is out of range or memory runs out. */
RT_API rt_router *rt_new_ml(int32_t nx, int32_t ny, int32_t nd, const int32_t *dx, const int32_t *dy,
                            int32_t nl, int32_t nlev, const int32_t *step, const int32_t *turn,
                            const int32_t *layer_cost, const int32_t *mode, int32_t rip_cost,
                            int32_t h_max, int32_t h_min, int32_t h_off);
RT_API void rt_free(rt_router *r);
/* The base via cost layer_cost was built from (>= 0; RT_EARG otherwise): a query's own
 * via_cost replaces it (rt_query).  Default: layer_cost[0 * nl + 1] (rt_new: via_cost). */
RT_API int rt_set_via_base(rt_router *r, int32_t base);

RT_API int32_t *rt_grid(rt_router *r, int32_t level, int32_t layer);   /* live value grid */
RT_API int32_t *rt_hard(rt_router *r, int32_t level, int32_t layer);   /* permanent grid: the snapshot,
                                                                         * later permanent claims and
                                                                         * pinned nets (rt_pin) */
RT_API uint8_t *rt_novia(rt_router *r);                    /* plane 0 */
RT_API uint8_t *rt_hard_novia(rt_router *r);
/* No-via planes.  rt_set_novia_planes(r, n), 1 <= n <= RT_MAXNV, only on a router with no
 * claim since rt_new / rt_new_ml (RT_ESTATE otherwise; RT_EARG if nc * (nl * nlev + n)
 * exceeds UINT32_MAX): the router gets n planes, the new ones empty.  rt_novia_plane /
 * rt_hard_novia_plane: plane s (NULL if s is out of range). */
RT_API int rt_set_novia_planes(rt_router *r, int32_t n);
RT_API int rt_novia_planes(rt_router *r);
RT_API uint8_t *rt_novia_plane(rt_router *r, int32_t s);
RT_API uint8_t *rt_hard_novia_plane(rt_router *r, int32_t s);

/* Permanent claims. */
RT_API int rt_claim_rect(rt_router *r, int32_t net, int32_t level, int32_t layer,
                         int32_t i0, int32_t j0, int32_t i1, int32_t j1);
RT_API int rt_novia_rect(rt_router *r, int32_t i0, int32_t j0, int32_t i1, int32_t j1);
RT_API int rt_novia_rect_n(rt_router *r, int32_t s, int32_t i0, int32_t j0, int32_t i1,
                           int32_t j1);                     /* on plane s */
/* No-via plane s, cells i0..i1 x j0..j1 (inclusive, clipped), claimed for net as a via's
 * no-via disc is: owned by net after rt_snapshot (rt_rip removes it), else permanent (also
 * for net = RT_BLOCK, as rt_novia_rect_n). */
RT_API int rt_block_vias(rt_router *r, int32_t net, int32_t s, int32_t i0, int32_t j0,
                         int32_t i1, int32_t j1);

/* Disc / path / via claims (owned by net after rt_snapshot).  The two-radius forms
 * claim levels 0 (r_t) and 1 (r_w); rt_add_via claims them on every layer. */
RT_API int rt_claim_disc(rt_router *r, int32_t net, int32_t layer, int32_t i, int32_t j,
                         int32_t r_t, int32_t r_w);
RT_API int rt_claim_path(rt_router *r, int32_t net, const int32_t *cells, int32_t n,
                         int32_t r_t, int32_t r_w);
RT_API int rt_add_via(rt_router *r, int32_t net, int32_t i, int32_t j, int32_t r_t, int32_t r_w,
                      int32_t r_space);
/* The same with one radius per level: rad[nlev], claimed in level order.  rt_add_via_ml
 * claims every layer (layer order, each in level order), then the novia disc r_space. */
RT_API int rt_claim_disc_ml(rt_router *r, int32_t net, int32_t layer, int32_t i, int32_t j,
                            const int32_t *rad);
RT_API int rt_claim_path_ml(rt_router *r, int32_t net, const int32_t *cells, int32_t n,
                            const int32_t *rad);
RT_API int rt_add_via_ml(rt_router *r, int32_t net, int32_t i, int32_t j, const int32_t *rad,
                         int32_t r_space);
/* rt_add_via_ml with one no-via disc per plane: nvrad[s] on plane s, s < rt_novia_planes
 * (a negative radius: none on that plane), in plane order. */
RT_API int rt_add_via_nv(rt_router *r, int32_t net, int32_t i, int32_t j, const int32_t *rad,
                         const int32_t *nvrad);

/* All current claims become permanent; ownership lists are cleared.  Every pinned net is
 * unpinned (its claims are permanent like the others).  Active reservations stay (not
 * permanent; still listed), used ones end.  Returns the number of (grid, cell) pairs held
 * by a pinned net or a reservation whose value differed from what the claims give (a
 * direct write landed there; the claims' value is kept); 0 without pins or reservations. */
RT_API int rt_snapshot(rt_router *r);
RT_API int rt_snapped(rt_router *r);
/* Remove every claim owned by net since the snapshot.  RT_ESTATE if net is pinned. */
RT_API int rt_rip(rt_router *r, int32_t net);

/* Pinned nets (Router.lock).  After rt_snapshot, rt_pin(net) folds net's claims into the
 * permanent grids (hard, hard_novia): a relaxed search cannot cross them and rt_rip refuses
 * the net.  rt_unpin undoes it.  While a net is pinned the router keeps base grids (the
 * permanent claims only); every permanent claim also writes them, and each cell net owns is
 * recomputed: hard = base folded with the pinned nets that own the cell, val = hard folded
 * with every owner (as rt_rip computes val).  The base is freed when nothing is pinned.
 * A direct write to val / hard / novia / hard_novia on a cell a pinned net owns is not
 * supported (pin, unpin and rt_snapshot recompute the cell).  0 < net < RT_BLOCK (RT_EARG);
 * rt_pin before rt_snapshot: RT_ESTATE.  Pinning a pinned net, or unpinning one that is
 * not, does nothing. */
RT_API int rt_pin(rt_router *r, int32_t net);
RT_API int rt_unpin(rt_router *r, int32_t net);
RT_API int rt_pinned(rt_router *r, int32_t net);    /* 1 if net is pinned */
RT_API int rt_has_base(rt_router *r);               /* 1 while a net is pinned or a reservation
                                                     * lives: the base grids exist */

/* Reservations (Router.reserve).  A reservation rid is an owner of value-grid cells for one
 * net (0 < net < BLOCK), kept in the cells' ownership lists (also before rt_snapshot) and,
 * like a pinned net, in the base model above.  Active (RT_RES_ACTIVE, from rt_reserve) it is
 * a pinned owner of value net: folded into hard and val, so no other net's search enters
 * its cells, no relaxed search crosses them and nothing rips it.  Used (RT_RES_USED,
 * rt_res_set) it folds into neither: its cells hold what the base and the other owners
 * give, it stays listed so that rt_res_set(rid, RT_RES_ACTIVE) restores it, and a relaxed
 * search of another net does not enter a cell of it that its net owns (the relax ban: that
 * rip would be wasted).  rt_release removes it.  rt_snapshot keeps the active ones (the new
 * base at their cells is the old base folded with every net that owns the cell) and ends
 * the used ones.  Reservations are on value grids only: never on a no-via or cut plane.
 * rt_reserve returns the new rid (1, 2, ...; never reused) or RT_EARG / RT_ENOMEM.
 * rt_res_cells: cells idx[n] (< nc) of value grid g; rt_res_path: around each cell
 * (layer * nc + idx) a disc of radius rad[level] (0..RT_MAXR) on every level of its layer,
 * as rt_claim_path_ml claims; rt_res_rect: the cells i0..i1 x j0..j1 (inclusive, clipped)
 * on every level of layer.  A bad or released rid: RT_EARG. */
#define RT_RES_ACTIVE 1
#define RT_RES_USED 2
RT_API int rt_reserve(rt_router *r, int32_t net);
RT_API int rt_res_cells(rt_router *r, int32_t rid, int32_t g, const int32_t *idx, int32_t n);
RT_API int rt_res_path(rt_router *r, int32_t rid, const int32_t *cells, int32_t n,
                       const int32_t *rad);
RT_API int rt_res_rect(rt_router *r, int32_t rid, int32_t layer, int32_t i0, int32_t j0,
                       int32_t i1, int32_t j1);
RT_API int rt_res_set(rt_router *r, int32_t rid, int32_t state);    /* RT_RES_* */
RT_API int rt_res_state(rt_router *r, int32_t rid);    /* RT_RES_*, 0: released / never made */
RT_API int rt_res_count(rt_router *r, int32_t rid);    /* (grid, cell) pairs it holds */
RT_API int rt_release(rt_router *r, int32_t rid);
/* The first active reservation holding cell idx of value grid g, 0 if none. */
RT_API int rt_res_at(rt_router *r, int32_t g, int32_t idx);
/* Number of (grid, cell) pairs owned by net. */
RT_API int rt_owned_count(rt_router *r, int32_t net);

/* 1 if a via centre fits at idx for net: novia (rt_via_ok_nv: no-via plane `plane`) is 0
 * and level 1 (rt_via_ok) or via_level (rt_via_ok_ml, rt_via_ok_nv) is 0 or net on every
 * layer. */
RT_API int rt_via_ok(rt_router *r, int32_t idx, int32_t net);
RT_API int rt_via_ok_ml(rt_router *r, int32_t idx, int32_t net, int32_t via_level);
RT_API int rt_via_ok_nv(rt_router *r, int32_t idx, int32_t net, int32_t via_level,
                        int32_t plane);
/* Distinct nets owning (via disc claims) any of the cells on grid level.
 * Writes up to cap nets to out, returns the total count. */
RT_API int rt_owners(rt_router *r, int32_t level, const int32_t *cells, int32_t n, int32_t *out,
                     int32_t cap);
/* 1 if every cell on level is 0 or net. */
RT_API int rt_path_free(rt_router *r, int32_t level, const int32_t *cells, int32_t n, int32_t net);

/* A* search.  Returns the path length (>= 1), 0 if no path, or < 0 on error.
 * The path is fetched with rt_get_path.  Only for a router with 2 layers, both
 * RT_MODE_ROUTE, and a symmetric layer cost (rt_new): RT_EARG otherwise. */
RT_API int rt_search(rt_router *r, int32_t net, const int32_t *src, int32_t nsrc,
                     const int32_t *tgt, int32_t ntgt, int32_t wide, int32_t has_goal,
                     int32_t gi, int32_t gj, int32_t has_max, int64_t max_cost, int32_t via_goal,
                     int32_t relax, int64_t *out_cost, int32_t *out_new_via, int64_t *out_expanded);
RT_API int rt_get_path(rt_router *r, int32_t *out, int32_t cap);
/* How the last rt_search / rt_search_ml ended: RT_S_FOUND (a path), RT_S_EXHAUSTED
 * (every reachable state expanded, no path), RT_S_MAX_COST (stopped at the first
 * state with cost > max_cost) or RT_S_MAX_EXPAND (rt_search_ml: stopped after
 * max_expand expanded states).  RT_S_EXHAUSTED after a search that returned an
 * error. */
#define RT_S_EXHAUSTED 0
#define RT_S_FOUND 1
#define RT_S_MAX_COST 2
#define RT_S_MAX_EXPAND 3
RT_API int rt_last_status(rt_router *r);

/* The general search, for any number of layers and levels.  With nl = 2, level =
 * wide, via_level = 1, every layer in layer_mask, no bans, max_expand = 0,
 * no_via = 0 and via_cost = -1 it returns exactly what rt_search returns (path,
 * cost, new_via, expanded states, status, trace). */
typedef struct {
    int32_t net;
    int32_t level;          /* grid level of the track cells */
    int32_t via_level;      /* grid level a via checks on every layer */
    int32_t has_goal, gi, gj;
    int32_t has_max;
    int32_t via_goal;       /* stop at a target or at the first cell where a via fits */
    int32_t relax;          /* may cross cells claimed since the snapshot, at rip_cost each */
    int32_t no_via;         /* no layer change and no via_goal via site */
    int32_t via_cost;       /* -1: a layer change from l to m costs layer_cost[l][m]; >= 0:
                             * max(0, via_cost + layer_cost[l][m] - base), base set by
                             * rt_set_via_base (capped at INT32_MAX) */
    uint32_t layer_mask;    /* bit l: layer l may be a search state */
    int64_t max_cost;       /* with has_max: stop at the first state with cost > max_cost */
    int64_t max_expand;     /* > 0: stop after this many expanded states; 0: no limit */
    const int32_t *src, *tgt, *ban;     /* encoded cells; ban: never entered */
    int32_t nsrc, ntgt, nban;
    int32_t via_plane;      /* the no-via plane a via site checks (0: novia) */
    uint32_t links_mask;    /* bit l: a state on layer l only where its links mask is set: the
                             * layer's area (rt_set_links_area) within its link radius of a seed
                             * (rt_links_mask); every bit must be a layer with an area */
    int32_t nseed;          /* the seeds of the links masks: cells idx (no layer), < nc */
    const int32_t *seed;
    const int32_t *vban;    /* cells idx (< nc) where no via goes: no layer change there, and a
                             * via_goal search does not end there at a new via */
    int32_t nvban;
} rt_query;
typedef struct {
    int64_t cost;           /* path cost, -1 if no path */
    int64_t expanded;       /* expanded states */
    int32_t new_via;        /* via_goal: the path ends at a new via site */
    int32_t status;         /* RT_S_* */
    int32_t npath;          /* path length, 0 if no path */
} rt_result;
/* Returns the path length (>= 1), 0 if no path, or < 0 on error; out may be NULL. */
RT_API int rt_search_ml(rt_router *r, const rt_query *q, rt_result *out);

/* Planes (Router layers with a plane_net).  Each plane has a cut plane p: a byte plane kept
 * exactly like a no-via plane (permanent value, ownership lists, rip, pins), byte plane
 * nnv + p, owner grid g = nl * nlev + nnv + p.  A cell is cut (1) where other-net copper
 * clears the plane.  rt_set_cut_planes(r, n), 0 <= n <= RT_MAXL, only on a router with no
 * claim yet and after rt_set_novia_planes (RT_ESTATE otherwise; RT_EARG if nc * (nl * nlev
 * + nnv + n) exceeds UINT32_MAX).  rt_set_plane: the plane's outline (nc bytes, 1 = the
 * plane may be there; NULL: everywhere, copied) and its neck test's levels lo2 <= hi2,
 * squared distances in cells (1 <= lo2, hi2 <= RT_MAXNECK2, hi2 - lo2 < RT_MAXNECKLEV; 0, 0:
 * no neck test).  rt_cut_disc / rt_cut_path claim discs on cut plane p (owned by net after
 * rt_snapshot, like rt_claim_disc); rt_cut_path claims around the cells of path on `layer`
 * only.  rt_cut_rect: a permanent claim of a cell rectangle (inclusive, clipped). */
RT_API int rt_set_cut_planes(rt_router *r, int32_t n);
RT_API int rt_cut_planes(rt_router *r);
RT_API uint8_t *rt_cut_plane(rt_router *r, int32_t p);
RT_API uint8_t *rt_hard_cut_plane(rt_router *r, int32_t p);
RT_API int rt_set_plane(rt_router *r, int32_t p, const uint8_t *outline, int32_t lo2,
                        int32_t hi2);
RT_API int rt_cut_disc(rt_router *r, int32_t net, int32_t p, int32_t i, int32_t j, int32_t rad);
RT_API int rt_cut_path(rt_router *r, int32_t net, int32_t p, int32_t layer, const int32_t *cells,
                       int32_t n, int32_t rad);
RT_API int rt_cut_rect(rt_router *r, int32_t p, int32_t i0, int32_t j0, int32_t i1, int32_t j1);
/* The split check, a pure what-if: the plane cells of p are the outline cells not cut; the
 * candidate is n discs, radius rad[k] around cell idx[k], cleared from them; the first nbase
 * of them (0 <= nbase <= n) are its base: "now" is then the plane with the base cleared too
 * (copper accepted but not laid yet), and only the other discs are the candidate.  Counts the
 * 4-connected pieces of the plane cells, now and with the candidate: raw, and at each level v
 * of the neck test, lo2 <= v <= hi2 (only the cells at squared distance >= v from every cell
 * that is not a plane cell, the grid's outside included; one exact Euclidean distance
 * transform and one union-find pass, O(nc)).  out[0], out[1]: raw and the most pieces at any
 * level now; out[2], out[3]: the same with the candidate.  Returns 1 if the raw count or the
 * count at any one level rises, 0 if not; changes nothing.  The counts of the plane itself are
 * cached until a cut plane may have changed.  Needs rt_set_plane. */
RT_API int rt_plane_split(rt_router *r, int32_t p, const int32_t *idx, const int32_t *rad,
                          int32_t n, int32_t nbase, int32_t *out);
/* Fixed copper (Router.add_fixed_segment / add_fixed_via): writes on a list of n cells idx
 * (< nc) of owner grid g, either a value grid g = level * nl + layer or a byte plane g =
 * nl * nlev + s (the no-via planes, then the cut planes).  rt_claim_cells: a permanent claim,
 * as rt_claim_rect makes one (hard, val and, while the base grids exist, base): net on a value
 * grid, 1 on a byte plane.  rt_set_cells (value grids only): a write that does not fold: the
 * permanent value becomes net (base while it exists, else hard), hard is that folded with the
 * cell's pinned owners and val is hard folded with every owner, as rt_rip and rt_pin compute
 * them. */
RT_API int rt_claim_cells(rt_router *r, int32_t net, int32_t g, const int32_t *idx, int32_t n);
RT_API int rt_set_cells(rt_router *r, int32_t net, int32_t g, const int32_t *idx, int32_t n);
/* Links layers.  rt_set_links_area(r, layer, area, r2): the layer's area (nc bytes, 1 =
 * links may run there; NULL: everywhere, copied) and its squared link radius in cells.
 * rt_links_mask writes to out (nc bytes) the mask a search with these seeds uses on that
 * layer: 1 where area is set and the squared Euclidean distance to the nearest seed is
 * <= r2 (one bounded distance pass over the seeds' box grown by the radius). */
RT_API int rt_set_links_area(rt_router *r, int32_t layer, const uint8_t *area, int32_t r2);
RT_API int rt_links_mask(rt_router *r, int32_t layer, const int32_t *seed, int32_t n,
                         uint8_t *out);
/* Heap pushes, pops and peak heap size of the last search. */
RT_API void rt_stats(rt_router *r, int64_t *out3);
#ifdef RT_TRACE

/* Search trace, compiled in only with -DRT_TRACE.  While cells != NULL, each
 * rt_search / rt_search_ml writes layer * nc + idx of every (layer, cell) it
 * expands, once, at its first expansion, in pop order, and the cost so far of
 * that expansion to cost (if not NULL).  Only the first cap entries are written.
 * cells == NULL turns tracing off.  The buffers must outlive every search while it
 * is on. */
RT_API int rt_trace(rt_router *r, uint32_t *cells, int32_t *cost, int32_t cap);
/* Distinct (layer, cell) expanded by the last search; may exceed cap. */
RT_API int32_t rt_trace_count(rt_router *r);
#endif

#endif

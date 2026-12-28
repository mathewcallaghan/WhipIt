"""Vectorized GF(2^16) arithmetic (polynomial 0x1100B) and Reed-Solomon syndrome/error solver."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, List, Optional, Sequence, Tuple

if TYPE_CHECKING:
    import numpy as np
else:
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]

GF_POLY = 0x1100B
GF_ORDER = 65536
GF_MAX = 65535  # 2^16 - 1

_TABLES: Optional[Tuple[np.ndarray, np.ndarray]] = None


def _get_tables() -> Tuple[Any, Any]:
    """Lazily builds doubled EXP and LOG lookup tables for GF(2^16) with primitive polynomial 0x1100B."""
    global _TABLES
    if _TABLES is not None:
        return _TABLES
    if np is None:
        raise RuntimeError("numpy is required for GF(2^16) CTDB repair")

    exp_tbl = np.zeros(GF_MAX * 2 + 2, dtype=np.uint16)
    log_tbl = np.zeros(GF_ORDER, dtype=np.int32)

    val = 1
    for i in range(GF_MAX):
        exp_tbl[i] = val
        exp_tbl[i + GF_MAX] = val
        log_tbl[val] = i
        val <<= 1
        if val & GF_ORDER:
            val ^= GF_POLY
    exp_tbl[GF_MAX * 2] = exp_tbl[0]
    exp_tbl[GF_MAX * 2 + 1] = exp_tbl[1]

    _TABLES = (exp_tbl, log_tbl)
    return _TABLES


def gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    exp_tbl, log_tbl = _get_tables()
    return int(exp_tbl[int(log_tbl[a]) + int(log_tbl[b])])


def gf_div(a: int, b: int) -> int:
    if b == 0:
        raise ZeroDivisionError("Division by zero in GF(2^16)")
    if a == 0:
        return 0
    exp_tbl, log_tbl = _get_tables()
    diff = int(log_tbl[a]) - int(log_tbl[b])
    if diff < 0:
        diff += GF_MAX
    return int(exp_tbl[diff])


def gf_pow(a: int, exp: int) -> int:
    if exp == 0:
        return 1
    if a == 0:
        return 0
    exp_tbl, log_tbl = _get_tables()
    idx = (int(log_tbl[a]) * exp) % GF_MAX
    return int(exp_tbl[idx])


def gf_inv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError("Zero has no multiplicative inverse in GF(2^16)")
    exp_tbl, log_tbl = _get_tables()
    return int(exp_tbl[GF_MAX - int(log_tbl[a])])


def compute_syndromes(words_matrix: np.ndarray, npar: int, chunk_rows: int = 64) -> np.ndarray:
    """Computes (npar, ncols) GF(2^16) syndromes S[r, c] = XOR_j words[j, c] * alpha^(r * j)."""
    if words_matrix.ndim != 2:
        raise ValueError("words_matrix must be 2-dimensional")
    nrows, ncols = words_matrix.shape
    syndromes = np.zeros((npar, ncols), dtype=np.uint16)
    if nrows == 0 or ncols == 0 or npar <= 0:
        return syndromes

    exp_tbl, log_tbl = _get_tables()
    syndromes[0] = np.bitwise_xor.reduce(words_matrix, axis=0)
    if npar == 1:
        return syndromes

    for r in range(1, npar):
        acc = np.zeros(ncols, dtype=np.uint16)
        for start in range(0, nrows, chunk_rows):
            block = words_matrix[start : start + chunk_rows]
            b_len = block.shape[0]
            j_idx = np.arange(start, start + b_len, dtype=np.int64)
            exps = ((r * (nrows - 1 - j_idx)) % GF_MAX)[:, None]
            logs = log_tbl[block]
            prod = np.where(block != 0, exp_tbl[logs + exps], np.uint16(0))
            acc ^= np.bitwise_xor.reduce(prod, axis=0)
        syndromes[r] = acc

    return syndromes


def encode_column_syndromes(col_words: Sequence[int], npar: int) -> Tuple[int, ...]:
    """Reference scalar syndrome computation for a single column vector."""
    arr = np.asarray(col_words, dtype=np.uint16).reshape(-1, 1)
    syn = compute_syndromes(arr, npar)
    return tuple(int(v) for v in syn[:, 0])


def _poly_eval(poly: Sequence[int], x: int) -> int:
    """Evaluates poly[0] + poly[1]*x + ... + poly[d]*x^d in GF(2^16)."""
    res = 0
    for coeff in reversed(poly):
        res = gf_mul(res, x) ^ coeff
    return res


def _poly_mul(a: Sequence[int], b: Sequence[int], max_len: Optional[int] = None) -> List[int]:
    out = [0] * (len(a) + len(b) - 1)
    for i, ca in enumerate(a):
        if ca == 0:
            continue
        for j, cb in enumerate(b):
            if cb == 0:
                continue
            out[i + j] ^= gf_mul(ca, cb)
    if max_len is not None:
        return out[:max_len]
    return out


def decode_column(
    syndrome_diff: Sequence[int],
    nrows: int,
    npar: int,
) -> Tuple[bool, List[Tuple[int, int]]]:
    """Solves Reed-Solomon errors for a column via Berlekamp-Massey, Chien search, and Forney.

    syndrome_diff[r] = S_local[r] ^ S_ref[r] = sum_k e_k * (alpha^j_k)^r for r = 0..npar-1.
    Returns (success, [(row_index, xor_error_value), ...]).
    """
    if len(syndrome_diff) != npar or npar <= 0:
        return False, []

    s = [int(v) & 0xFFFF for v in syndrome_diff]
    if not any(s):
        return True, []
    if nrows <= 0 or nrows > GF_MAX:
        return False, []

    # Berlekamp-Massey algorithm over GF(2^16)
    c_poly: List[int] = [1]
    b_poly: List[int] = [1]
    l_deg = 0
    shift = 1
    b_disp = 1

    for n in range(npar):
        discrepancy = s[n]
        for i in range(1, l_deg + 1):
            if i < len(c_poly) and c_poly[i] != 0 and s[n - i] != 0:
                discrepancy ^= gf_mul(c_poly[i], s[n - i])

        if discrepancy == 0:
            shift += 1
        else:
            t_poly = list(c_poly)
            scale = gf_div(discrepancy, b_disp)
            needed = shift + len(b_poly)
            if len(c_poly) < needed:
                c_poly.extend([0] * (needed - len(c_poly)))
            for i, coeff in enumerate(b_poly):
                if coeff != 0:
                    c_poly[i + shift] ^= gf_mul(scale, coeff)

            if 2 * l_deg <= n:
                l_deg = n + 1 - l_deg
                b_poly = t_poly
                b_disp = discrepancy
                shift = 1
            else:
                shift += 1

    while len(c_poly) > 1 and c_poly[-1] == 0:
        c_poly.pop()

    err_count = len(c_poly) - 1
    if err_count <= 0 or err_count > (npar // 2):
        return False, []

    # Chien search: X_k = alpha^(nrows - 1 - j), evaluate Lambda at X_k^-1
    exp_tbl, _ = _get_tables()
    roots: List[Tuple[int, int, int]] = []  # (row_idx, X_k, X_k_inv)
    for j in range(nrows):
        p_pow = (nrows - 1 - j) % GF_MAX
        inv_pow = (GF_MAX - p_pow) % GF_MAX
        x_inv = int(exp_tbl[inv_pow])
        if _poly_eval(c_poly, x_inv) == 0:
            x_val = int(exp_tbl[p_pow])
            roots.append((j, x_val, x_inv))

    if len(roots) != err_count:
        return False, []

    # Forney algorithm for FCR = 0:
    # Omega(x) = (S(x) * Lambda(x)) mod x^npar
    # e_k = X_k * Omega(X_k^-1) / Lambda'(X_k^-1)
    omega = _poly_mul(s, c_poly, max_len=npar)
    c_deriv = [c_poly[i] if (i % 2 == 1) else 0 for i in range(1, len(c_poly))]

    fixes: List[Tuple[int, int]] = []
    for row_idx, x_val, x_inv in roots:
        num = gf_mul(x_val, _poly_eval(omega, x_inv))
        den = _poly_eval(c_deriv, x_inv)
        if den == 0:
            return False, []
        mag = gf_div(num, den)
        if mag == 0:
            return False, []
        fixes.append((row_idx, mag))

    # Strict post-decode verification: fixes MUST reproduce every syndrome diff
    for r in range(npar):
        chk = 0
        for row_idx, mag in fixes:
            p_pow = (r * (nrows - 1 - row_idx)) % GF_MAX
            chk ^= gf_mul(mag, int(exp_tbl[p_pow]))
        if chk != s[r]:
            return False, []

    return True, fixes

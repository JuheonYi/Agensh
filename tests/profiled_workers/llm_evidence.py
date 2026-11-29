"""Compare the native witness to the recording for one fixture session."""
from collections import Counter
from math import isfinite


def compare_calls(native_rows, recorded_rows):
    native = Counter(map(tuple, native_rows))
    actual = Counter(map(tuple, recorded_rows))
    if not native and not actual:
        status = "NOT_VERIFIED"  # e.g. the 1.0.70 transcript has no usage records
    elif actual == native and all(isinstance(k, str) and k and type(ms) in (int, float)
                                  and isfinite(ms) and ms >= 0 for k, ms in native):
        status = "PASS"
    else:
        status = "FAIL"
    return {
        "llm_status": status,
        "llm_native_calls": sum(native.values()),
        "llm_recorded_calls": sum(actual.values()),
        "llm_ends_matched": sum((native & actual).values()),
    }

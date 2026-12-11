"""Linear and shape-preserving cubic interpolation of Worker timings."""

from bisect import bisect_right


def endpoint_slope(width, other_width, slope, other_slope):
    derivative = ((2 * width + other_width) * slope - width * other_slope) / (width + other_width)
    if derivative * slope <= 0:
        return 0.0
    if slope * other_slope <= 0 and abs(derivative) > 3 * abs(slope):
        return 3 * slope
    return derivative


def batch_time_curve(points, limit, *, cubic):
    sizes, times = zip(*points)
    if len(points) == 1:
        return [times[0]] * limit
    widths = [b - a for a, b in zip(sizes, sizes[1:])]
    slopes = [(b - a) / width for a, b, width in zip(times, times[1:], widths)]
    derivatives = [slopes[0]]
    for left, right, h_left, h_right in zip(slopes, slopes[1:], widths, widths[1:]):
        w_left, w_right = 2 * h_right + h_left, h_right + 2 * h_left
        derivatives.append((w_left + w_right) / (w_left / left + w_right / right)
                           if left * right > 0 else 0.0)
    derivatives.append(slopes[-1])
    if len(slopes) > 1:
        derivatives[0] = endpoint_slope(widths[0], widths[1], slopes[0], slopes[1])
        derivatives[-1] = endpoint_slope(widths[-1], widths[-2], slopes[-1], slopes[-2])

    def predict(size):
        index = min(len(widths) - 1, max(0, bisect_right(sizes, size) - 1))
        fraction = (size - sizes[index]) / widths[index]
        start, end = times[index:index + 2]
        if not cubic or not 0 <= fraction <= 1:
            return max(1e-9, start + fraction * (end - start))
        u = fraction
        return ((1 + 2 * u) * (1 - u) ** 2 * start + u ** 2 * (3 - 2 * u) * end
                + widths[index] * u * (1 - u)
                * ((1 - u) * derivatives[index] - u * derivatives[index + 1]))

    return [predict(size) for size in range(1, limit + 1)]

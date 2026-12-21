import numpy as np
import cv2

from src.computer_use.fast_actor.route_memory import RouteView, ViewGeometry


def texture():
    return np.random.default_rng(7).integers(0, 256, (360, 640), np.uint8)


def test_projection_uses_screen_fractions_and_clockwise_rotation():
    image = texture()
    affine = cv2.getRotationMatrix2D((320, 180), -3., 1.05)
    affine[:, 2] += [19., -8.]
    shifted = cv2.warpAffine(image, affine, (640, 360))
    old, new = [ViewGeometry.extract(frame) for frame in (image, shifted)]
    delta = old.displacement(new)
    np.testing.assert_allclose(delta['center_shift_xy'], [19/640, -8/360], atol=.0025)
    assert abs(delta['clockwise_deg'] - 3) < .2
    assert abs(delta['scale'] - 1.05) < .01
    assert delta['inliers'] > delta['pairs']/2


def test_stationary_badge_and_unrelated_scenes_do_not_establish_alignment():
    old = texture()
    new = np.flipud(old).copy()
    old[20:93, 30:112] = new[20:93, 30:112]
    assert ViewGeometry.extract(old).displacement(ViewGeometry.extract(new)) is None
    assert ViewGeometry.extract(np.zeros_like(old)) is None
    assert ViewGeometry.extract(old).displacement(None) is None


def test_capture_geometry_normalizes_downsampling_without_saving_screenshots():
    gray = texture()
    pixels = cv2.cvtColor(cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGRA)
    route = RouteView.capture(pixels, {'relative_counts': [0, 0]})
    assert route.geometry.displacement(ViewGeometry.extract(gray))['center_shift_xy'] == [0., 0.]
    assert route.geometry.descriptors.shape[1] == 32
    assert route.geometry.points.shape[1] == 2

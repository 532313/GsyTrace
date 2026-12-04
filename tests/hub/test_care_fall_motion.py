"""Synthetic 8 Hz pose observations for the fall-motion decision."""
import copy
import unittest

from test_care_detect import DOWN, UP, decision, frame


FORWARD = (.50, .72, .51, .78, .52, .82, .54, .89)
QUICK_SIT = (.50, .43, .51, .65, .61, .69, .60, .89)
DEEP_SQUAT = (.50, .53, .53, .77, .61, .72, .49, .90)
PICK_UP = (.38, .69, .50, .52, .51, .69, .50, .89)
STEP_MS = 125


def person_pose(t, joints):
    sample = frame(t, joints)
    points = sample['people'][0]['keypoints']
    sx, sy, hx, hy = joints[:4]
    # Keep the head and hands attached to the upper body when its projection changes.
    head_x, head_y = sx + .35 * (sx - hx), sy + .35 * (sy - hy)
    for index, offset in enumerate((0, -.007, .007, -.014, .014)):
        points[index] = [head_x + offset, head_y, .95]
    for offset, elbow, hand in ((-.025, 7, 9), (.025, 8, 10)):
        points[elbow] = [.55 * sx + .45 * hx + offset, .55 * sy + .45 * hy, .95]
        points[hand] = [.1 * sx + .9 * hx + offset, .1 * sy + .9 * hy, .95]
    return sample


def trajectory(keyframes):
    observations = []
    for (start, before), (end, after) in zip(keyframes, keyframes[1:]):
        for t in range(start, end, STEP_MS):
            amount = (t - start) / (end - start)
            joints = tuple(a + amount * (b - a) for a, b in zip(before, after))
            observations.append(person_pose(t, joints))
    observations.append(person_pose(*keyframes[-1]))
    return observations


def fall_toward(posture, observed_after_ms=750):
    return trajectory([(0, UP), (750, UP), (1250, posture), (1250 + observed_after_ms, posture)])


class FallMotionTests(unittest.TestCase):
    def assert_fall_observed(self, observations):
        result = decision(observations)
        self.assertEqual(result['decision'], 'fall', result)
        self.assertLessEqual(result['at_ms'], observations[-1]['t_ms'], result)

    def assert_no_fall(self, observations):
        result = decision(observations)
        self.assertNotEqual(result['decision'], 'fall', result)

    def test_fall_toward_lens_with_foreshortened_torso(self):
        self.assert_fall_observed(fall_toward(FORWARD))

    def test_side_fall_does_not_need_more_than_a_short_observation(self):
        self.assert_fall_observed(fall_toward(DOWN, observed_after_ms=500))

    def test_getting_up_before_the_near_ground_observation_finishes_does_not_alert(self):
        observations = trajectory([(0, UP), (750, UP), (1250, DOWN), (1375, DOWN),
                                   (1500, UP), (2250, UP)])
        self.assert_no_fall(observations)

    def test_one_implausible_low_pose_does_not_produce_a_fall(self):
        observations = trajectory([(0, UP), (750, UP), (1250, DOWN)])[:-2]
        observations.extend([person_pose(1125, DOWN), person_pose(1250, UP)])
        self.assert_no_fall(observations)

    def test_quick_sit_and_deep_squat_with_recovery(self):
        for posture in (QUICK_SIT, DEEP_SQUAT):
            with self.subTest(posture=posture):
                self.assert_no_fall(trajectory([(0, UP), (750, UP), (1125, posture),
                                               (1750, posture), (2250, UP), (2625, UP)]))

    def test_bend_and_reach_without_hip_collapse(self):
        self.assert_no_fall(trajectory([(0, UP), (750, UP), (1125, PICK_UP), (1500, PICK_UP),
                                       (2000, UP), (2375, UP)]))

    def test_one_missing_sample_still_leaves_observed_descent(self):
        observations = fall_toward(DOWN)
        self.assert_fall_observed([item for item in observations if item['t_ms'] != 1125])

    def test_long_capture_gap_cannot_be_treated_as_descent(self):
        observations = fall_toward(DOWN)
        self.assert_no_fall([item for item in observations if not 750 < item['t_ms'] < 1375])

    def test_separate_second_person_invalidates_fall_track(self):
        for score in (.92, .37):
            with self.subTest(score=score):
                observations = fall_toward(DOWN)
                for item in observations:
                    if item['t_ms'] < 875:
                        continue
                    other = person_pose(item['t_ms'], UP)['people'][0]
                    other['score'] = score
                    for point in other['keypoints']:
                        point[0] += .25
                    item['people'].append(other)
                self.assert_no_fall(observations)

    def test_weak_duplicate_with_matching_head_and_shoulders_keeps_the_track(self):
        observations = fall_toward(DOWN)
        landing = next(item for item in observations if item['t_ms'] == 1250)
        duplicate = copy.deepcopy(landing['people'][0])
        duplicate['score'] = .35
        for point in duplicate['keypoints'][11:]:
            point[0] -= .12  # The lower-body prediction can differ after impact.
        landing['people'].append(duplicate)
        self.assert_fall_observed(observations)

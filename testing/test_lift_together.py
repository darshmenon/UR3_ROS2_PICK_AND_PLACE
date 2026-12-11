"""lift_together with a fake robot: one number per arm, which is also the hand height."""
import types

import numpy as np

import dual_pick as dp


class Fake:
    def __init__(self, gain, finger=0.5):
        self.q, self.gain, self.js = np.zeros(2), gain, {f"{s}_{dp.FINGER}": finger for s in ("left", "right")}
        self.dual = types.SimpleNamespace(tool={"left": 0, "right": 1}, update=lambda q: setattr(self, "plan_q", q),
                                          placement=lambda i: types.SimpleNamespace(translation=[0, 0, self.plan_q[i]]))

    def cols(self, side):
        return [0] if side == "left" else [1]

    def hand(self, side):
        i = self.cols(side)[0]
        return np.array([0, 0, self.q[i] * self.gain[i]])

    def move(self, waypoints, step, what, **kw):
        self.q = waypoints[-1].copy()


PATH = [np.full(2, h) for h in np.linspace(0, 0.08, 6)]


def test_level_arms_reach_the_top():
    robot = Fake((1.0, 1.0))
    assert dp.lift_together(robot, PATH, "lift") is None
    assert np.allclose(robot.q, 0.08)


def test_leading_arm_is_held_back_for_the_lagging_one():
    robot = Fake((0.7, 1.0))
    assert dp.lift_together(robot, PATH, "lift") is None
    assert abs(robot.hand("left")[2] - robot.hand("right")[2]) <= dp.LEVEL
    assert robot.q[1] < 0.07


def test_empty_hand_stops_the_lift():
    robot = Fake((1.0, 1.0), finger=10.0)
    assert "closed on nothing" in dp.lift_together(robot, PATH, "lift")

"""Whole-arm clearance between two arms, from a Pinocchio dual-arm model (ur_dual_coordination.kinematics.DualArm)."""
import numpy as np


def stacked_distance(dual_arm):
    """Callable (q_left, q_right) -> smallest distance in metres between sampled points along the two arms."""
    def distance(ql, qr):
        q = np.zeros(dual_arm.nv)
        q[dual_arm.left_cols] = ql
        q[dual_arm.right_cols] = qr
        return dual_arm.min_arm_distance(q)
    return distance

# Wheeled Folding Dual-Arm Robot Skills

## Coordinate Frame Convention
- **Navigation (`navigate_to`)**: Use global `map` (or `odom`) coordinates in metres and radians.
- **Relative Driving (`drive_relative`)**: Expressed in `base_link` (`+x` forward, `+y` left, `+yaw` CCW).
- **Manipulation (`move_arms`)**: Once the base is stationary at the workstation, work in `base_link` coordinates to avoid SLAM drift affecting arm precision.

## Safety Interlocks
1. **Elevated Torso Speed Limit**: Lower the torso below `safe_travel_torso_height_m` before commanding high-speed base travel.
2. **Folding Sequence**:
   - Stop the base (`stationary = true`).
   - Move both arms to `stow_joints_rad` via `set_arm_joints`.
   - Call `set_torso_posture(preset="fold")`.
3. **Emergency Stop**: `stop_base` uses the independent `/interrupts` channel and halts motion immediately. A hardware E-Stop latch requires operator recovery before resuming.

## Recovery & Replanning
- If a motion fails or stops midway (e.g. `obstacle_stop` or `stalled`), inspect the returned receipt, wait for `stop_confirmed=true`, and call `capture_scene` for a fresh snapshot before issuing any new motion command.

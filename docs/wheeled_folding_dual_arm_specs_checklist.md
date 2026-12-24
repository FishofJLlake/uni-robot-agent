# 待补充机器人资料与底层接口清单（轮式折叠双臂机器人）

本文档仅列出当前 `uni_robot_agent/integrations/wheeled_folding_dual_arm/` 适配模块中采用 **Mock/占位配置**、需要真机研发与硬件团队补充的资料及底层接口。通用工具层（`uni_robot_agent/tools/mobile_manipulation/`）、`devices-2` 协议、安全联锁逻辑与状态聚合骨架已落地并可通过 Mock 测试。

---

## 一、本体与运动学（Body & Kinematics）

| 序号 | 待补充资料 | 用途与影响 | 对应代码文件 | 对应配置项 / TODO |
|---|---|---|---|---|
| 1 | 完整 URDF 与简化碰撞网格（STL/DAE/OBJ） | FK/IK 校验、碰撞预检、`robot_resources` 导出与 Web/仿真可视化 | `uni_robot_agent/integrations/wheeled_folding_dual_arm/config.py`<br>`environment/adapter.py` | `templates/robot_profile.example.json` → `urdf_path`、`metadata.urdf_status` |
| 2 | 轮式底盘驱动构型与几何参数 | 决定横向速度约束（`max_vy_m_s`）、包络避障与安全停靠距离 | `environment/safety.py`<br>`tools/mobile_manipulation/base.py` | `base.drive_type`（`differential` / `mecanum` / `ackermann`）、`base.footprint_m`、`base.control_frame` |
| 3 | 底盘运动限幅与控制频率 | 速度/加速度硬限幅、有界速度段时长切分 | `environment/safety.py`<br>`environment/adapter.py` | `base.max_vx_m_s`、`base.max_vy_m_s`、`base.max_wz_rad_s`、`base.max_linear_accel_m_s2`、`base.max_angular_accel_rad_s2`、`base.control_frequency_hz`、`base.max_segment_duration_s` |
| 4 | 折叠/升降躯干自由度与关节限位 | 升降高度范围、折叠关节与腰部旋转关节限位、折叠/展开安全位姿 | `tools/mobile_manipulation/torso.py`<br>`environment/safety.py` | `torso.lift_joint_name`、`torso.fold_joint_name`、`torso.waist_joint_name`、`torso.min_height_m`、`torso.max_height_m`、`torso.home_height_m`、`torso.folded_height_m`、`torso.fold_angle_limits_rad`、`torso.waist_yaw_limits_rad`、`torso.folded_angle_rad`、`torso.unfolded_angle_rad`、`torso.max_lift_speed_m_s` |
| 5 | 双臂自由度（6/7-DoF）、关节名、限位与工作空间 | 关节空间控制、Cartesian 目标安全包络与 `home`/`stow` 收纳姿态 | `environment/safety.py`<br>`environment/state.py` | `arms[].name`、`arms[].control_frame`、`arms[].joint_names`、`arms[].joint_limits_rad`、`arms[].home_joints_rad`、`arms[].stow_joints_rad`、`arms[].workspace_min_m`、`arms[].workspace_max_m`、`arms[].rotation_radius_m` |
| 6 | 末端执行器型号（二指夹爪 / 多指灵巧手） | 行程（`max_opening_m`）、力控范围、或灵巧手自由度与预设抓握手势 | `config.py`<br>`tools/mobile_manipulation/arms.py` | `grippers[].effector_type`、`grippers[].joint_names`、`grippers[].joint_limits`、`grippers[].max_opening_m`、`grippers[].grasp_site_description`（如上灵巧手，需补充各指关节 Schema） |
| 7 | 安全联锁阈值与机械约束 | 举升状态下底盘限速、折叠前双臂收纳容差与静止速度容差 | `environment/safety.py` | `safety.safe_travel_torso_height_m`、`safety.elevated_torso_max_vx_m_s`、`safety.elevated_torso_max_wz_rad_s`、`safety.arm_stow_tolerance_rad`、`safety.base_stationary_vx_tol_m_s`、`safety.base_stationary_wz_tol_rad_s` |
| 8 | 坐标系定义（TF 树） | 确保导航 `map`/`odom` 与桌面操作 `base_link` 刚性切换无误差 | `environment/state.py`<br>`environment/adapter.py` | `base.world_frame`、`base.control_frame`、`torso.control_frame`、`arms[].control_frame`、`cameras[].mount_frame` |

---

## 二、感知与标定（Perception & Calibration）

| 序号 | 待补充资料 | 用途与影响 | 对应代码文件 | 对应配置项 / TODO |
|---|---|---|---|---|
| 1 | 各相机型号、安装位置、分辨率与帧率 | 决定是否开启深度与标定能力、相机命名一致性 | `config.py`<br>`environment/adapter.py` | `templates/robot_profile.example.json` → `cameras[]`（`name`、`role`、`width`、`height`、`has_depth`、`has_calibration`、`mount_frame`） |
| 2 | 相机内参与畸变参数 | `locate` 像素反投影与多视角三角化精度（论文消融证实标定比深度更关键） | `environment/bridge.py`<br>`environment/adapter.py` | `templates/calibration.example.json` → `cameras.<name>.intrinsic_K`、`distortion_model`、`distortion_coeffs` |
| 3 | 手眼标定与外参（`T_parent_from_optical`） | 将腕部/头部相机像素坐标精确变换至 `base_link` 双臂基座系 | `environment/bridge.py`<br>`environment/adapter.py` | `templates/calibration.example.json` → `cameras.<name>.parent_frame`、`optical_frame`、`T_parent_from_optical` |
| 4 | 图像与深度采集接口及对齐方式 | 确保 RGB 与深度图同帧、同分辨率对齐（禁止旧 RGB 配新深度） | `environment/bridge.py`（`Ros2BridgeStub` / `SdkBridgeStub`） | RGB / Depth / `CameraInfo` 话题名或 SDK 拉流接口，及硬件对齐开关说明 |
| 5 | 时间戳同步策略 | 移动中拍照必须将图像与同刻 `odom`/`map` 及关节角绑定为不可变快照 | `environment/bridge.py`（`capture_frames`） | 相机与里程计/关节状态时钟源（`steady_clock` / PTP / ROS `/clock`）及最大允许时间偏差 |

---

## 三、底层通信与控制（Low-Level Comm & Control）

| 序号 | 待补充资料 | 用途与影响 | 对应代码文件 | 对应配置项 / TODO |
|---|---|---|---|---|
| 1 | 底层通信协议选型与命名空间 | 决定启用 `Ros2BridgeStub` 还是 `SdkBridgeStub`（ROS 2 Topic/Service/Action 或 gRPC/WebSocket/Vendor SDK） | `environment/bridge.py` | `bridge.mode`（当前为 `"mock"`）、`bridge.ros2_namespace`、`bridge.sdk_endpoint`、`bridge.command_timeout_s` |
| 2 | 底盘速度指令与导航 Action 接口 | 实现 `execute_base_velocity` 与 `execute_navigation_goal` | `environment/bridge.py`（`Ros2BridgeStub` / `SdkBridgeStub`） | 例如 `/cmd_vel`（`geometry_msgs/Twist`）、`/odom`（`nav_msgs/Odometry`）、Nav2 `NavigateToPose` Action 名称与返回错误码 |
| 3 | 躯干升降 / 折叠 / 腰部控制接口 | 实现 `execute_torso_targets` 与 `execute_operation("fold"|"unfold")` | `environment/bridge.py` | 控制器 Topic / Service / Action 名称、输入单位（m 或 rad）、到位判据与失败码 |
| 4 | 双臂笛卡尔/关节控制与 IK 接口 | 实现 `execute_arm_poses` 与 `execute_arm_joints`（底层若无 IK 需明确是否由机载适配层引入 MoveIt/DLS） | `environment/bridge.py` | 左/右臂独立或双臂同步控制接口、位姿四元数顺序（`xyzw` vs `wxyz`）、参考系、速度缩放参数 |
| 5 | 夹爪 / 灵巧手控制与反馈接口 | 实现 `execute_grippers`（含力控/开合到位/电流或力反馈字段） | `environment/bridge.py` | 控制指令结构、实测开合度单位、夹持检测/打滑信号 |
| 6 | 回零、折叠/展开位姿、急停与复位接口 | 实现 `execute_operation`、`emergency_stop`、`clear_estop` 及 `replanning` 停稳证据 | `environment/bridge.py` | 硬件 E-Stop 信号源、软件急停服务、急停解除/人工恢复流程、**`stop_confirmed`（电机静止确认）** 判据 |
| 7 | 看门狗超时与断连自保策略 | 确保 Agent/网络断开后底盘与双臂自动刹停 | `environment/bridge.py`<br>`environment/safety.py` | `safety.watchdog_timeout_s`、机载端控制租约（Lease）与断连降级策略 |
| 8 | 状态反馈结构与电池/故障码定义 | 完善 `StateAggregator` 与 Web 监控遥测卡片及告警 | `environment/state.py` | `fault_codes` 字典、电量百分比/电压字段、障碍物触发/急停状态位 |

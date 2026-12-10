from setuptools import setup

package_name = "ur_force_control"

setup(
    name=package_name,
    version="0.0.0",
    packages=[package_name],
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + package_name]),
        ("share/" + package_name, ["package.xml"]),
        ("share/" + package_name + "/launch", [
            "launch/ft_monitor.launch.py",
            "launch/wrench_estimator.launch.py",
            "launch/joint_impedance.launch.py",
            "launch/admittance.launch.py",
            "launch/real_current_sensing.launch.py",
        ]),
    ],
    install_requires=["setuptools"],
    zip_safe=True,
    maintainer="darsh",
    maintainer_email="darshmenon02@gmail.com",
    description="Force/torque compliant grasping for UR3",
    license="MIT",
    entry_points={
        "console_scripts": [
            "ft_monitor_node = ur_force_control.ft_monitor_node:main",
        ],
    },
)

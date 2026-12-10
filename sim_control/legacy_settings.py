"""旧参数文件（lastConfiguration.json）里 SIM 段的合并规则。

不依赖 Qt，迁移命令只导入这个模块，不会拉起界面代码。从微流控主窗口 ``control_wangbo/main.py``
原样搬来；两套系统共用。
"""

from __future__ import annotations

from sim_control.config_store import app_config_from_dict, app_config_to_dict


def clone_sim_app_config(config):
    """通过配置序列化往返生成深拷贝，避免直接修改调用方持有的 AppConfig。"""
    return app_config_from_dict(app_config_to_dict(config))


def merge_legacy_sim_control_payload(base_config, legacy_payload):
    """把旧配置文件中的 SIM 片段合并到当前默认配置，同时保留当前配置路径。"""
    merged = clone_sim_app_config(base_config)
    if not legacy_payload:
        return merged

    legacy_config = app_config_from_dict(legacy_payload)
    merged.daq = legacy_config.daq
    merged.camera = legacy_config.camera
    merged.timing = legacy_config.timing
    merged.z_scan = legacy_config.z_scan
    merged.reconstruction = legacy_config.reconstruction
    merged.pattern_files = list(legacy_config.pattern_files)
    merged.selected_running_order = legacy_config.selected_running_order
    merged.selected_laser_nm = legacy_config.selected_laser_nm
    # 机器红光身份必须随配置一起合并，否则加载 647 机器配置会回落默认 638。
    merged.red_laser_nm = legacy_config.red_laser_nm
    merged.selected_running_order = ""
    # LED 的本机连接参数和工作预设由当前机器管理，旧实验配置不覆盖它。
    merged.config_path = base_config.config_path
    return merged

"""Aliyun ECS and CDT OpenAPI client wrapper."""

from __future__ import annotations

import json
import math

from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_openapi.client import Client as OpenApiClient
from alibabacloud_tea_util import models as util_models
try:
    from Tea.exceptions import TeaException
except Exception:  # Tea 为传递依赖，缺失时退化为通用异常，保证可导入
    TeaException = Exception

from .models import (
    AccountCfg,
    ArrearsError,
    CloudAPIError,
    DUTY_TAG_KEY,
    InstanceObs,
    LOGGER,
    NoStockError,
    OBS_NOT_FOUND,
    OBS_RUNNING,
    OBS_STARTING,
    OBS_STOPPED_KM,
    OBS_STOPPED_SC,
    OBS_STOPPING,
    OBS_UNKNOWN,
)

# 欠费相关错误码：精确匹配 + 前缀匹配
_ARREARS_EXACT = {"InvalidAccountStatus.NotEnoughBalance"}
_ARREARS_PREFIX = ("Arrearage", "OverduePayment")


def _tea_code(e: BaseException) -> str:
    return str(getattr(e, "code", "") or "")


def _tea_msg(e: BaseException) -> str:
    return str(getattr(e, "message", "") or "")


def _resp_summary(resp: object) -> object:
    if isinstance(resp, dict):
        return {k: type(v).__name__ for k, v in resp.items()}
    return type(resp).__name__


def _is_mainland_region(region: str) -> bool:
    """CDT 内地流量池判定：cn-* 地域且非香港（与已投产项目 CDT-Monitor 的分类一致）。
    内地池（20GB 免费额度）与非内地池（200GB）分开计量，香港属非内地池。"""
    return region.startswith("cn-") and region != "cn-hongkong"


def _sum_non_mainland(details: list) -> float:
    """对 TrafficDetails 按 BusinessRegionId 分类，只累加非内地池流量（字节）。"""
    total = 0.0
    for d in details:
        if not isinstance(d, dict) or not isinstance(d.get("BusinessRegionId"), str) or not d["BusinessRegionId"].strip():
            raise ValueError("CDT 明细缺少有效地域")
        try:
            if isinstance(d.get("Traffic"), bool):
                raise ValueError("布尔值不是流量")
            value = float(d["Traffic"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("CDT 明细缺少有效 Traffic 数值") from exc
        if not math.isfinite(value) or value < 0:
            raise ValueError("CDT 流量必须是有限非负数")
        if not _is_mainland_region(d["BusinessRegionId"]):
            total += value
    return total


def _parse_traffic_gb(resp: object) -> float:
    """从 ListCdtInternetTraffic 响应解析当月非内地池累积流量（字节→GB）。

    响应结构经已投产项目实战确认：TrafficDetails[].{BusinessRegionId, Traffic}，
    可能嵌在 Data 下；按 BusinessRegionId 分地域。阈值判断针对 200GB 非内地池，
    因此必须分类过滤——内地流量（若有）不得计入，否则虚增消耗、提前误触发换班。
    只接受明确可分类的 TrafficDetails；结构漂移必须报错，不猜测数值或流量池。
    """
    if not isinstance(resp, dict) or not resp:
        raise ValueError("CDT 响应为空或不是对象")
    # 权威路径：TrafficDetails 分类聚合（顶层优先，Data 嵌套兜底）
    for container in (resp, resp.get("Data")):
        if not isinstance(container, dict):
            continue
        td = container.get("TrafficDetails")
        if isinstance(td, list):
            return _sum_non_mainland(td) / (1024 ** 3)
        if "TrafficDetails" in container:
            raise ValueError("CDT TrafficDetails 不是列表")
    raise ValueError("CDT 响应缺少 TrafficDetails 列表，拒绝推测流量")


class AliyunAccountClient:
    """封装单账号的 ECS + CDT 泛化 OpenAPI 调用（不依赖产品 SDK 模型类）。"""

    def __init__(self, cfg: AccountCfg) -> None:
        self.cfg = cfg
        ecs_ep = cfg.ecs_endpoint or f"ecs.{cfg.region}.aliyuncs.com"
        cdt_ep = cfg.cdt_endpoint or "cdt.aliyuncs.com"
        self.ecs_client = self._build(ecs_ep)
        self.cdt_client = self._build(cdt_ep)

    def _build(self, endpoint: str) -> OpenApiClient:
        c = open_api_models.Config()
        c.access_key_id = self.cfg.access_key_id
        c.access_key_secret = self.cfg.access_key_secret
        c.endpoint = endpoint
        return OpenApiClient(c)

    # —— 泛化 OpenAPI 调用（契约第 0 节）——
    def _call(self, client: OpenApiClient, action: str, version: str, query: dict) -> dict:
        params = open_api_models.Params(
            action=action,
            version=version,
            protocol="HTTPS",
            pathname="/",
            method="POST",
            auth_type="AK",
            style="RPC",
            req_body_type="formData",
            body_type="json",
        )
        # RPC 查询参数在 Tea OpenAPI 的签名链路中必须是字符串；整数等值会被
        # urllib.parse.quote 当作 bytes 分支处理，并触发 encoding TypeError。
        rpc_query = {
            str(k): (v if isinstance(v, str) else str(v))
            for k, v in query.items()
            if v is not None
        }
        request = open_api_models.OpenApiRequest(query=rpc_query)
        # Tea RuntimeOptions 的超时单位是毫秒，而不是秒。
        runtime = util_models.RuntimeOptions(read_timeout=10_000, connect_timeout=5_000)
        try:
            resp = client.call_api(params, request, runtime)
        except TeaException as e:
            self._raise_for_code(_tea_code(e), _tea_msg(e))
        except Exception as e:                      # 网络/序列化等未知错误
            raise CloudAPIError(f"{action} 调用异常: {e}") from e
        if not isinstance(resp, dict):
            raise CloudAPIError(f"{action} 返回非对象响应")
        # 通用 OpenAPI 客户端返回 {body, headers, statusCode} 包装；业务字段
        # （Instances、TrafficDetails 等）位于 body 中。
        body = resp.get("body")
        return body if isinstance(body, dict) else resp

    @staticmethod
    def _raise_for_code(code: str, message: str) -> None:
        c = code or ""
        if "NoStock" in c:
            raise NoStockError(f"{c}: {message}")
        if c in _ARREARS_EXACT or c.startswith(_ARREARS_PREFIX):
            raise ArrearsError(f"{c}: {message}")
        raise CloudAPIError(f"{c}: {message}")

    # —— 观测 ——
    def get_instance_obs(self) -> InstanceObs:
        query = {
            "RegionId": self.cfg.region,
            "InstanceIds": json.dumps([self.cfg.instance_id]),
            "PageSize": 10,
        }
        resp = self._call(self.ecs_client, "DescribeInstances", "2014-05-26", query)
        container = resp.get("Instances")
        if not isinstance(container, dict) or not isinstance(container.get("Instance"), list):
            raise CloudAPIError("DescribeInstances 响应缺少有效 Instances.Instance 列表")
        insts = container["Instance"]
        if not insts:
            return InstanceObs(exists=False, obs=OBS_NOT_FOUND)
        if len(insts) != 1 or not isinstance(insts[0], dict) or insts[0].get("InstanceId") != self.cfg.instance_id:
            raise CloudAPIError("DescribeInstances 返回的实例与请求目标不一致")
        inst = insts[0]
        status = str(inst.get("Status", "") or "")
        stopped_mode = str(inst.get("StoppedMode", "") or "")

        if status == "Running":
            obs = OBS_RUNNING
        elif status == "Starting":
            obs = OBS_STARTING
        elif status == "Stopping":
            obs = OBS_STOPPING
        elif status == "Stopped":
            obs = OBS_STOPPED_SC if stopped_mode == "StopCharging" else OBS_STOPPED_KM
        else:
            # 新增/短暂云侧状态不能冒充“实例不存在”；未知态只等待和告警。
            obs = OBS_UNKNOWN

        locks = (inst.get("OperationLocks") or {}).get("OperationLock") or []
        lock_recycling = any(str(lk.get("LockReason", "")) == "Recycling" for lk in locks)
        eip_bound = self._is_eip_bound(inst)
        duty_on = self._duty_tag_on(inst)
        return InstanceObs(
            exists=True,
            obs=obs,
            status=status,
            stopped_mode=stopped_mode,
            lock_recycling=lock_recycling,
            eip_bound=eip_bound,
            duty_on=duty_on,
            instance_name=str(inst.get("InstanceName", "") or "").strip(),
        )

    def _is_eip_bound(self, inst: dict) -> bool:
        eip = self.cfg.eip
        ea = inst.get("EipAddress")
        if isinstance(ea, dict):
            v = ea.get("IpAddress")
            if isinstance(v, str) and v == eip:
                return True
            if isinstance(v, list) and eip in v:
                return True
        elif isinstance(ea, str) and ea == eip:
            return True
        pa = inst.get("PublicIpAddress")
        if isinstance(pa, dict):
            pa = pa.get("IpAddress")
        if isinstance(pa, list) and eip in pa:
            return True
        if isinstance(pa, str) and pa == eip:
            return True
        return False

    @staticmethod
    def _duty_tag_on(inst: dict) -> bool:
        tags = (inst.get("Tags") or {}).get("Tag") or []
        for t in tags:
            key = t.get("TagKey") or t.get("Key")
            val = t.get("TagValue") or t.get("Value")
            if key == DUTY_TAG_KEY and str(val).lower() == "on":
                return True
        return False

    # —— 写操作（全部幂等）——
    def start_instance(self) -> None:
        obs = self.get_instance_obs()
        if obs.obs == OBS_UNKNOWN:
            raise CloudAPIError("实例状态未知，暂不启动")
        if not obs.exists:
            raise CloudAPIError(f"实例 {self.cfg.instance_id} 不存在，无法拉起")
        if obs.obs in (OBS_RUNNING, OBS_STARTING):
            return  # 幂等：已运行/启动中直接返回
        self._call(
            self.ecs_client, "StartInstance", "2014-05-26",
            {"RegionId": self.cfg.region, "InstanceId": self.cfg.instance_id},
        )

    def stop_instance_stopcharging(self) -> None:
        obs = self.get_instance_obs()
        if obs.obs == OBS_UNKNOWN:
            raise CloudAPIError("实例状态未知，暂不停机")
        if obs.obs == OBS_NOT_FOUND:
            return
        if obs.exists and obs.obs == OBS_STOPPED_SC:
            return  # 幂等：已是节省停机
        self._call(
            self.ecs_client, "StopInstance", "2014-05-26",
            {
                "RegionId": self.cfg.region,
                "InstanceId": self.cfg.instance_id,
                "StoppedMode": "StopCharging",
            },
        )

    def set_duty(self, on: bool) -> None:
        if on:
            query = {
                "RegionId": self.cfg.region,
                "ResourceId.1": self.cfg.instance_id,
                "ResourceType": "instance",
                "Tag.1.Key": DUTY_TAG_KEY,
                "Tag.1.Value": "on",
            }
            self._call(self.ecs_client, "TagResources", "2014-05-26", query)
        else:
            query = {
                "RegionId": self.cfg.region,
                "ResourceId.1": self.cfg.instance_id,
                "ResourceType": "instance",
                "TagKey.1": DUTY_TAG_KEY,
            }
            self._call(self.ecs_client, "UntagResources", "2014-05-26", query)

    def get_traffic_gb(self) -> float:
        # CDT ListCdtInternetTraffic（version 2021-08-13，与已投产项目实战用法对齐）：
        # 账号维度当月公网累积用量（字节），按 BusinessRegionId 分地域明细返回。
        # _parse_traffic_gb 只统计非内地池（阈值针对 200GB 非内地免费额度）；
        # 解析失败记日志并抛 CloudAPIError。
        resp = self._call(self.cdt_client, "ListCdtInternetTraffic", "2021-08-13", {})
        try:
            return _parse_traffic_gb(resp)
        except Exception as e:
            LOGGER.error("流量解析失败，响应摘要: %r", _resp_summary(resp))
            raise CloudAPIError(f"ListCdtInternetTraffic 流量解析失败: {e}") from e

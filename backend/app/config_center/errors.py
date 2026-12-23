"""配置中心异常（统一 HTTP 映射与安全消息，不携带密文/明文）。"""


class ConfigCenterError(Exception):
    """配置中心业务异常基类。"""

    def __init__(self, message: str, *, http_status: int = 422, code: str = "CONFIG_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.http_status = http_status
        self.code = code


class UnknownModelTypeError(ConfigCenterError):
    """模型类型未声明（含未知字符串）。"""

    def __init__(self) -> None:
        super().__init__(
            "未声明的模型类型", http_status=404, code="MODEL_TYPE_UNKNOWN"
        )


class ReservedModelTypeError(ConfigCenterError):
    """模型类型在表结构预留但当前不开放写入（vlm）。"""

    def __init__(self) -> None:
        super().__init__(
            "该模型类型暂未开放配置（当前无调用方）",
            http_status=422,
            code="MODEL_TYPE_RESERVED",
        )


class ModelConfigNotFoundError(ConfigCenterError):
    """尚未创建过该作用域 + 模型类型的配置。"""

    def __init__(self) -> None:
        super().__init__(
            "模型配置不存在", http_status=404, code="MODEL_CONFIG_NOT_FOUND"
        )


class ConfigVersionConflictError(ConfigCenterError):
    """乐观锁版本不匹配（并发修改或客户端版本过期）。"""

    def __init__(self) -> None:
        super().__init__(
            "配置版本冲突，请刷新后重试",
            http_status=409,
            code="CONFIG_VERSION_CONFLICT",
        )


class ConfigStateError(ConfigCenterError):
    """状态机不允许当前操作（如对已撤销配置轮换、回滚到非历史版本）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, http_status=409, code="MODEL_CONFIG_STATE_CONFLICT")


class ConfigValidationError(ConfigCenterError):
    """字段校验失败（reason/base_url/model_name/api_key/权重等）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, http_status=422, code="CONFIG_VALIDATION_ERROR")


class ModelConfigResolutionError(Exception):
    """运行时解密/解析模型配置失败（fail-closed；不回落 `.env`）。"""

    def __init__(self, model_type: str, code: str = "MODEL_CONFIG_UNAVAILABLE") -> None:
        super().__init__(code)
        self.model_type = model_type
        self.code = code
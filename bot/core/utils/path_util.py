from bot.core import logger
from bot.core.utils.media_utils import file_uri_to_path, is_file_uri


def path_Mapping(mappings, srcPath: str) -> str:
    """路径映射处理函数。按 "原路径:目标路径" 规则重写路径。
    Args:
        mappings: 映射规则列表
        srcPath: 原路径
    Returns:
        str: 处理后的路径
    """
    for mapping in mappings:
        from_, separator, to_ = mapping.partition(":")
        if not separator or not from_ or not to_:
            logger.warning(f"路径映射规则错误: {mapping}")
            continue

        from_ = from_.removesuffix("/")
        to_ = to_.removesuffix("/")

        url = file_uri_to_path(srcPath) if is_file_uri(srcPath) else srcPath
        if url.startswith(from_):
            srcPath = url.replace(from_, to_, 1)
            logger.info(f"路径映射: {url} -> {srcPath}")
            return srcPath
    return srcPath

import base64
import random
import time
from typing import Dict, List, Optional, Any

import requests

from common.Logger import logger
from common.config import Config


class GitHubClient:
    GITHUB_API_URL = "https://api.github.com/search/code"

    def __init__(self, tokens: List[str]):
        self.tokens = [token.strip() for token in tokens if token.strip()]
        self._token_ptr = 0
        # 记录每个 token 的限流恢复时间
        self._token_reset_time: Dict[str, float] = {}
        # 连续空页面计数
        self._consecutive_empty_pages = 0

    def _next_token(self, check_rate_limit: bool = True) -> Optional[str]:
        """获取下一个可用 token，智能跳过限流的 token"""
        if not self.tokens:
            return None

        current_time = time.time()
        max_attempts = len(self.tokens)

        for _ in range(max_attempts):
            token = self.tokens[self._token_ptr % len(self.tokens)]
            self._token_ptr += 1

            token = token.strip() if isinstance(token, str) else token

            # 检查 token 是否在限流恢复期
            if check_rate_limit and token in self._token_reset_time:
                reset_time = self._token_reset_time[token]
                if current_time < reset_time:
                    continue

            return token

        return None

    def _seconds_until_any_token_available(self) -> float:
        """计算距离任一 token 可用还需等待的秒数。"""
        if not self.tokens:
            return 60.0

        current_time = time.time()
        waits = []
        for token in self.tokens:
            reset_time = self._token_reset_time.get(token)
            if reset_time and current_time < reset_time:
                waits.append(reset_time - current_time)
            else:
                return 0.0

        return min(waits) if waits else 0.0

    def _mark_token_rate_limited(self, token: str, reset_time: Optional[int] = None):
        """标记 token 被限流"""
        if reset_time:
            # GitHub 返回的是 Unix timestamp
            self._token_reset_time[token] = float(reset_time)
        else:
            # 默认 60 秒后恢复
            self._token_reset_time[token] = time.time() + 60

    def search_for_keys(self, query: str, max_retries: int = 5) -> Dict[str, Any]:
        all_items = []
        total_count = 0
        expected_total = None
        pages_processed = 0

        # 统计信息
        total_requests = 0
        failed_requests = 0
        rate_limit_hits = 0
        self._consecutive_empty_pages = 0

        for page in range(1, 11):
            page_result = None
            page_success = False

            for attempt in range(1, max_retries + 1):
                current_token = self._next_token()
                rate_limit_reset = None

                if not current_token:
                    wait_for_token = min(max(self._seconds_until_any_token_available() + random.uniform(0.3, 1.0), 1.0), 120.0)
                    logger.warning(f"⏳ All tokens are cooling down, waiting {wait_for_token:.1f}s before retrying")
                    time.sleep(wait_for_token)
                    continue

                headers = {
                    "Accept": "application/vnd.github.v3+json",
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
                }

                if current_token:
                    current_token = current_token.strip()
                    headers["Authorization"] = f"token {current_token}"

                params = {
                    "q": query,
                    "per_page": 100,
                    "page": page
                }

                try:
                    total_requests += 1
                    # 获取随机proxy配置
                    proxies = Config.get_random_proxy()
                    if proxies:
                        response = requests.get(self.GITHUB_API_URL, headers=headers, params=params, timeout=30, proxies=proxies)
                    else:
                        response = requests.get(self.GITHUB_API_URL, headers=headers, params=params, timeout=30)

                    rate_limit_remaining = response.headers.get('X-RateLimit-Remaining')
                    rate_limit_reset = response.headers.get('X-RateLimit-Reset')

                    # 记录限流信息
                    if rate_limit_remaining:
                        if int(rate_limit_remaining) < 3:
                            logger.warning(f"⚠️ Rate limit low: {rate_limit_remaining} remaining, token: {current_token[:8]}...")
                        # 如果 token 之前被标记过限流，现在有剩余了，说明恢复了
                        if current_token in self._token_reset_time and int(rate_limit_remaining) > 5:
                            del self._token_reset_time[current_token]

                    # 检查是否触发限流 (403/429)
                    if response.status_code in (403, 429):
                        rate_limit_hits += 1
                        # 清除该 token 的缓存，让下次尝试跳过它
                        if rate_limit_reset:
                            self._mark_token_rate_limited(current_token, int(rate_limit_reset))
                        else:
                            self._mark_token_rate_limited(current_token)

                        wait = min(2 ** attempt + random.uniform(0, 1), 60)
                        if rate_limit_reset:
                            reset_wait = max(int(rate_limit_reset) - int(time.time()) + 1, 1)
                            wait = min(max(wait, reset_wait), 120)
                        if attempt >= 3:
                            logger.warning(f"❌ Rate limit hit, status:{response.status_code} (attempt {attempt}/{max_retries}) - waiting {wait:.1f}s")
                        time.sleep(wait)
                        continue

                    response.raise_for_status()
                    page_result = response.json()
                    page_success = True
                    break

                except requests.exceptions.HTTPError as e:
                    status = e.response.status_code if e.response else None
                    failed_requests += 1
                    if e.response is not None:
                        rate_limit_reset = e.response.headers.get('X-RateLimit-Reset')

                    if status is None:
                        # HTTP None error - 网络问题
                        if attempt == max_retries:
                            logger.error(f"❌ Network connection error after {max_retries} attempts on page {page}")
                        time.sleep(min(2 ** attempt, 30))
                        continue

                    if status in (403, 429):
                        rate_limit_hits += 1
                        if rate_limit_reset:
                            self._mark_token_rate_limited(current_token, int(rate_limit_reset))
                        else:
                            self._mark_token_rate_limited(current_token)

                        wait = min(2 ** attempt + random.uniform(0, 1), 60)
                        if rate_limit_reset:
                            reset_wait = max(int(rate_limit_reset) - int(time.time()) + 1, 1)
                            wait = min(max(wait, reset_wait), 120)
                        if attempt >= 3:
                            logger.warning(f"❌ Rate limit hit, status:{status} (attempt {attempt}/{max_retries}) - waiting {wait:.1f}s")
                        time.sleep(wait)
                        continue
                    else:
                        # 其他HTTP错误
                        if attempt == max_retries:
                            logger.error(f"❌ HTTP {status} error after {max_retries} attempts on page {page}")
                        time.sleep(2 ** attempt)
                        continue

                except requests.exceptions.RequestException as e:
                    failed_requests += 1
                    wait = min(2 ** attempt, 30)

                    # 只在最后一次尝试时记录网络错误
                    if attempt == max_retries:
                        logger.error(f"❌ Network error after {max_retries} attempts on page {page}: {type(e).__name__}")

                    time.sleep(wait)
                    continue

            if not page_success or not page_result:
                if page == 1:
                    # 第一页失败是严重问题
                    logger.error(f"❌ First page failed for query: {query[:50]}...")
                    break
                # 后续页面失败不记录，统计信息会体现
                continue

            pages_processed += 1

            if page == 1:
                total_count = page_result.get("total_count", 0)
                expected_total = min(total_count, 1000)

            items = page_result.get("items", [])
            current_page_count = len(items)

            if current_page_count == 0:
                self._consecutive_empty_pages += 1
                # 连续 3 个空页面则停止
                if self._consecutive_empty_pages >= 3:
                    logger.info(f"📭 Stopped after {self._consecutive_empty_pages} consecutive empty pages")
                    break
                if expected_total and len(all_items) < expected_total:
                    continue
                else:
                    break
            else:
                self._consecutive_empty_pages = 0

            all_items.extend(items)

            if expected_total and len(all_items) >= expected_total:
                break

            if page < 10:
                sleep_time = random.uniform(0.5, 1.5)
                logger.info(f"⏳ Processing query: 【{query}】,page {page},item count: {current_page_count},expected total: {expected_total},total count: {total_count},random sleep: {sleep_time:.1f}s")
                time.sleep(sleep_time)

        final_count = len(all_items)

        # 检查数据完整性
        if expected_total and final_count < expected_total:
            discrepancy = expected_total - final_count
            if discrepancy > expected_total * 0.1:  # 超过10%数据丢失
                logger.warning(f"⚠️ Significant data loss: {discrepancy}/{expected_total} items missing ({discrepancy / expected_total * 100:.1f}%)")

        # 主要成功日志 - 一条日志包含所有关键信息
        logger.info(f"🔍 GitHub search complete: query:【{query}】 | page success count:{pages_processed} | items count:{final_count}/{expected_total or '?'} | total requests:{total_requests} ")

        result = {
            "total_count": total_count,
            "incomplete_results": final_count < expected_total if expected_total else False,
            "items": all_items
        }

        return result

    def get_file_content(self, item: Dict[str, Any], max_retries: int = 3) -> Optional[str]:
        """获取文件内容，带重试机制和超时"""
        repo_full_name = item["repository"]["full_name"]
        file_path = item["path"]

        metadata_url = f"https://api.github.com/repos/{repo_full_name}/contents/{file_path}"
        headers = {
            "Accept": "application/vnd.github.v3+json",
        }

        token = self._next_token(check_rate_limit=False)
        if token:
            headers["Authorization"] = f"token {token}"

        proxies = Config.get_random_proxy()

        logger.info(f"🔍 Processing file: {metadata_url}")

        for attempt in range(1, max_retries + 1):
            try:
                if proxies:
                    metadata_response = requests.get(metadata_url, headers=headers, timeout=15, proxies=proxies)
                else:
                    metadata_response = requests.get(metadata_url, headers=headers, timeout=15)

                # 检查是否触发限流
                if metadata_response.status_code in (403, 429):
                    rate_limit_reset = metadata_response.headers.get('X-RateLimit-Reset')
                    if token and rate_limit_reset:
                        self._mark_token_rate_limited(token, int(rate_limit_reset))
                    elif token:
                        self._mark_token_rate_limited(token)

                    wait = 2 ** attempt
                    if attempt < max_retries:
                        time.sleep(wait)
                        # 获取新 token 重试
                        token = self._next_token(check_rate_limit=False)
                        if token:
                            headers["Authorization"] = f"token {token}"
                        continue
                    else:
                        logger.warning(f"⚠️ Rate limited after {max_retries} attempts, skipping file")
                        return None

                metadata_response.raise_for_status()
                file_metadata = metadata_response.json()

                encoding = file_metadata.get("encoding")
                content = file_metadata.get("content")

                if encoding == "base64" and content:
                    try:
                        decoded_content = base64.b64decode(content).decode('utf-8')
                        return decoded_content
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to decode base64 content: {e}, falling back to download_url")

                download_url = file_metadata.get("download_url")
                if not download_url:
                    logger.warning(f"⚠️ No download URL found for file: {metadata_url}")
                    return None

                if proxies:
                    content_response = requests.get(download_url, headers=headers, timeout=15, proxies=proxies)
                else:
                    content_response = requests.get(download_url, headers=headers, timeout=15)

                logger.info(f"⏳ checking for keys from:  {download_url},status: {content_response.status_code}")

                if content_response.status_code in (403, 429):
                    rate_limit_reset = content_response.headers.get('X-RateLimit-Reset')
                    if token and rate_limit_reset:
                        self._mark_token_rate_limited(token, int(rate_limit_reset))
                    elif token:
                        self._mark_token_rate_limited(token)

                    if attempt < max_retries:
                        wait = 2 ** attempt
                        time.sleep(wait)
                        token = self._next_token(check_rate_limit=False)
                        if token:
                            headers["Authorization"] = f"token {token}"
                        continue
                    else:
                        logger.warning(f"⚠️ Rate limited after {max_retries} attempts, skipping file")
                        return None

                content_response.raise_for_status()
                return content_response.text

            except requests.exceptions.Timeout:
                if attempt == max_retries:
                    logger.warning(f"⚠️ Timeout after {max_retries} attempts for file: {metadata_url}")
                time.sleep(2 ** attempt)
                continue

            except requests.exceptions.RequestException as e:
                if attempt == max_retries:
                    logger.error(f"❌ Failed to fetch file content after {max_retries} attempts: {metadata_url}, {type(e).__name__}")
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                return None

        return None

    @staticmethod
    def create_instance(tokens: List[str]) -> 'GitHubClient':
        return GitHubClient(tokens)

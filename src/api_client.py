"""
API client for communicating with DFN webapp upload endpoints.
"""

import asyncio
import mimetypes
import ssl

import aiohttp
import certifi
from pathlib import Path
from typing import Optional, Tuple
import logging

logger = logging.getLogger(__name__)

# Build the TLS trust store from certifi's bundled CA bundle rather than relying on
# the platform default. PyInstaller-frozen builds (notably on macOS) don't reliably
# expose a usable system CA store to OpenSSL, which otherwise surfaces as
# SSLCertVerificationError: unable to get local issuer certificate.
_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


class SurveyLookupError(Exception):
    """Raised when the webapp cannot resolve an upload key to a survey name."""


class APIClient:
    """Client for DFN webapp upload API."""

    def __init__(self, base_url: str = "https://find.gfo.rocks"):
        self.base_url = base_url
        self.session: Optional[aiohttp.ClientSession] = None

    async def __aenter__(self):
        """Create session on context enter."""
        connector = aiohttp.TCPConnector(ssl=_SSL_CONTEXT)
        self.session = aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=300, connect=30)
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Close session on context exit."""
        if self.session:
            await self.session.close()

    async def check_image_uploaded(self, upload_key: str, filename: str) -> bool:
        """
        Check if an image has already been uploaded.

        Args:
            upload_key: Survey upload key (UUID)
            filename: Name of the file to check

        Returns:
            True if already uploaded, False if new
        """
        if not self.session:
            raise RuntimeError("APIClient must be used as context manager")

        url = f"{self.base_url}/survey/upload/check/"
        data = {"key": upload_key, "image": filename}

        try:
            async with self.session.post(url, data=data) as response:
                if response.status == 200:
                    text = await response.text()
                    return text.strip() == "1"
                else:
                    logger.warning(
                        f"Check image uploaded returned status {response.status} for {filename}"
                    )
                    return False
        except aiohttp.ClientError as e:
            logger.error(f"Error checking if image uploaded: {e}")
            raise

    async def resolve_survey_name(self, upload_key: str) -> str:
        """
        Resolve an upload key to a displayable survey name.

        Args:
            upload_key: Survey upload key.

        Returns:
            Non-empty survey display name.

        Raises:
            RuntimeError: If the client is not open.
            SurveyLookupError: If the key cannot be resolved or the response is invalid.
            aiohttp.ClientError: For network failures.
        """
        if not self.session:
            raise RuntimeError("APIClient must be used as context manager")

        url = f"{self.base_url}/survey/upload/resolve/"
        data = {"key": upload_key}

        try:
            async with self.session.post(url, data=data) as response:
                if response.status == 404:
                    raise SurveyLookupError("Upload Key was not recognised by the webapp.")
                if response.status >= 500:
                    raise SurveyLookupError(
                        "The webapp could not confirm this Upload Key right now "
                        f"(HTTP {response.status})."
                    )
                if response.status != 200:
                    raise SurveyLookupError(
                        f"The webapp could not confirm this Upload Key (HTTP {response.status})."
                    )

                try:
                    payload = await response.json()
                except Exception as e:
                    raise SurveyLookupError(
                        "The webapp returned an invalid survey lookup response."
                    ) from e

                survey_name = str(payload.get("survey_name") or "").strip()
                if not survey_name:
                    raise SurveyLookupError(
                        "The webapp did not return a survey name for this Upload Key."
                    )

                return survey_name
        except aiohttp.ClientError:
            logger.error("Network error resolving survey name", exc_info=True)
            raise

    async def upload_image(
        self, upload_key: str, image_type: str, file_path: Path
    ) -> Tuple[bool, str]:
        """
        Upload an image to the DFN webapp.

        Args:
            upload_key: Survey upload key (UUID)
            image_type: One of 'survey', 'training_true', 'training_false', 'orthomosaic'
            file_path: Path to the image file

        Returns:
            Tuple of (success: bool, message: str)
        """
        if not self.session:
            raise RuntimeError("APIClient must be used as context manager")

        url = f"{self.base_url}/survey/upload/"

        try:
            with open(file_path, "rb") as f:
                data = aiohttp.FormData()
                data.add_field("key", upload_key)
                data.add_field("image_type", image_type)
                content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                data.add_field(
                    "image",
                    f,
                    filename=file_path.name,
                    content_type=content_type,
                )

                async with self.session.post(url, data=data) as response:
                    text = await response.text()
                    text = text.strip()

                    if response.status == 200:
                        if text == "SUCCESS" or text == "ALREADY_UPLOADED":
                            return True, text
                        else:
                            logger.warning(
                                f"Upload returned unexpected response for {file_path.name}: {text}"
                            )
                            return False, text
                    else:
                        logger.error(
                            f"Upload failed with status {response.status} for {file_path.name}: {text}"
                        )
                        return False, f"HTTP {response.status}: {text}"

        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as e:
            # str(TimeoutError()) is empty, so fall back to the exception name
            reason = str(e) or type(e).__name__
            logger.error(f"Network error uploading {file_path.name}: {reason}")
            return False, f"Network error: {reason}"
        except OSError as e:
            logger.error(f"File error uploading {file_path.name}: {e}")
            return False, str(e)

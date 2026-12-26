"""vSphere REST API client wrapper - Docker/Environment version."""

import base64
from typing import Any, Dict, Optional

import requests
import urllib3

from .credentials import get_credentials, is_insecure, resolve_vcenter_host


class VSphereClient:
    """vSphere REST API client with session management."""

    def __init__(self, hostname: str, verify_ssl: Optional[bool] = None):
        # Raises ValueError before any credential is read or sent.
        self.hostname = resolve_vcenter_host(hostname)
        self.base_url = f"https://{self.hostname}/rest"
        self.session = requests.Session()
        self.session_token: Optional[str] = None

        # Determine SSL verification
        if verify_ssl is None:
            verify_ssl = not is_insecure()

        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            self.session.verify = False
        else:
            self.session.verify = True

    def authenticate(self) -> None:
        """Authenticate and get session token."""
        username, password = get_credentials(self.hostname)

        # Create basic auth header
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        headers = {"Authorization": f"Basic {credentials}"}

        try:
            response = self.session.post(
                f"{self.base_url}/com/vmware/cis/session", headers=headers, timeout=30
            )
            response.raise_for_status()

            self.session_token = response.json()["value"]
            self.session.headers.update({"vmware-api-session-id": self.session_token})

        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"Authentication failed: {str(e)}") from e

    def get(self, endpoint: str, *, allow_missing: bool = True) -> Dict[str, Any]:
        """Make authenticated GET request."""
        if not self.session_token:
            self.authenticate()

        try:
            response = self.session.get(f"{self.base_url}/{endpoint}", timeout=30)

            if response.status_code == 401:
                # Token expired, re-authenticate
                self.authenticate()
                response = self.session.get(f"{self.base_url}/{endpoint}", timeout=30)

            if response.status_code == 404 and allow_missing:
                # vSphere API returns 404 for empty collections (e.g. no snapshots)
                return {"value": []}
            response.raise_for_status()
            json_response: Dict[str, Any] = response.json()
            return json_response

        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"GET request failed: {str(e)}") from e

    def post(
        self, endpoint: str, data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Make authenticated POST request."""
        if not self.session_token:
            self.authenticate()

        try:
            response = self.session.post(
                f"{self.base_url}/{endpoint}", json=data, timeout=30
            )

            if response.status_code == 401:
                # Token expired, re-authenticate
                self.authenticate()
                response = self.session.post(
                    f"{self.base_url}/{endpoint}", json=data, timeout=30
                )

            response.raise_for_status()
            return response.json() if response.content else {}

        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"POST request failed: {str(e)}") from e

    def delete(self, endpoint: str) -> Dict[str, Any]:
        """Make authenticated DELETE request."""
        if not self.session_token:
            self.authenticate()

        try:
            response = self.session.delete(f"{self.base_url}/{endpoint}", timeout=30)

            if response.status_code == 401:
                # Token expired, re-authenticate
                self.authenticate()
                response = self.session.delete(f"{self.base_url}/{endpoint}", timeout=30)

            response.raise_for_status()
            return response.json() if response.content else {}

        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"DELETE request failed: {str(e)}") from e

    def patch(self, endpoint: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Make authenticated PATCH request."""
        if not self.session_token:
            self.authenticate()

        try:
            response = self.session.patch(
                f"{self.base_url}/{endpoint}", json=data, timeout=30
            )

            if response.status_code == 401:
                # Token expired, re-authenticate
                self.authenticate()
                response = self.session.patch(
                    f"{self.base_url}/{endpoint}", json=data, timeout=30
                )

            response.raise_for_status()
            return response.json() if response.content else {}

        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"PATCH request failed: {str(e)}") from e

    def close(self) -> None:
        """Close session and logout."""
        if self.session_token:
            try:
                self.session.delete(f"{self.base_url}/com/vmware/cis/session")
            except requests.exceptions.RequestException:
                pass  # Ignore logout errors
        self.session.close()

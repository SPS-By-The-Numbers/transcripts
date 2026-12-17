"""The few vast.ai REST calls we need.

The key goes in a header, never the URL. URLs end up in exception text and logs.
"""

import json
import logging
import time

import requests

logger = logging.getLogger(__name__)

SERVER = "https://console.vast.ai"


class VastError(Exception):
    pass


class Vast:
    def __init__(self, api_key, server=SERVER, sleep=time.sleep):
        self.server = server
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.sleep = sleep

    def _call(self, method, path, params=None, body=None, ok=()):
        for attempt in range(5):
            try:
                response = requests.request(
                    method, self.server + path, headers=self.headers, params=params,
                    json=body, timeout=60)
            except requests.RequestException as e:
                # Creating is the one call that must not be repeated blindly. It might have worked.
                if method == "PUT":
                    raise VastError(f"{method} {path}: {type(e).__name__}") from None
                problem = type(e).__name__
            else:
                if response.ok or response.status_code in ok:
                    return response.json() if response.content else {}
                problem = f"{response.status_code} {response.text[:300]}"
                if response.status_code not in (429, 500, 502, 503, 504) or (
                        method == "PUT" and response.status_code != 429):
                    raise VastError(f"{method} {path}: {problem}")
            self.sleep(3 * 2**attempt)
        raise VastError(f"{method} {path}: giving up after {problem}")

    def instances(self, label):
        """All instances with this label. Raises rather than guessing, so that a broken
        listing is never mistaken for "nothing is running"."""
        found, token = [], None
        while True:
            params = {"select_filters": "{}", "limit": 25,
                      "order_by": json.dumps([{"col": "id", "dir": "asc"}])}
            if token:
                params["after_token"] = token
            page = self._call("GET", "/api/v1/instances/", params=params)
            if "instances" not in page:
                raise VastError("instance list has an unexpected format")
            found += page["instances"]
            token = page.get("next_token")
            if not token:
                return [i for i in found if i.get("label") == label]

    def instance(self, instance_id):
        return self._call("GET", f"/api/v0/instances/{instance_id}/",
                          params={"owner": "me"}).get("instances")

    def offers(self, *, hours, min_ram_gb, max_dph, disk_gb):
        query = {
            "verified": {"eq": True}, "rentable": {"eq": True}, "rented": {"eq": False},
            "external": {"eq": False},
            "num_gpus": {"eq": 1},
            "gpu_total_ram": {"gte": 10 * 1000},
            # WhisperX 3.8 uses torch 2.8, built for CUDA 12.8.
            "cuda_max_good": {"gte": 12.8},
            # Those builds have no kernels for Pascal and older cards, such as the P40 and P100.
            "compute_cap": {"gte": 700},
            # Diarization is the slow part and runs on the CPU.
            "cpu_cores_effective": {"gte": 10},
            "cpu_ram": {"gte": min_ram_gb * 1000},
            "reliability": {"gte": 0.97},
            "direct_port_count": {"gte": 1},
            "inet_down": {"gte": 400},  # The image is large, and loading it is billed.
            "duration": {"gte": hours * 3600},
            "dph_total": {"lte": max_dph},
            "order": [["dph_total", "asc"]],
            "type": "on-demand",
            "allocated_storage": disk_gb,
            "limit": 20,
        }
        offers = self._call("POST", "/api/v0/bundles/", body=query)["offers"]
        # Docker Hub, where the image is, is often unreachable from China.
        return [o for o in offers if not (o.get("geolocation") or "").endswith("CN")]

    def create(self, offer_id, *, image, label, disk_gb, onstart):
        result = self._call("PUT", f"/api/v0/asks/{offer_id}/", body={
            "client_id": "me", "image": image, "label": label, "disk": disk_gb,
            "env": {}, "onstart": onstart, "runtype": "ssh_direc ssh_proxy",
            "cancel_unavail": True})
        if not result.get("success"):
            raise VastError(f"could not rent offer {offer_id}")
        return result["new_contract"]

    def destroy(self, instance_id):
        self._call("DELETE", f"/api/v0/instances/{instance_id}/", body={}, ok=(404,))


def ssh_addresses(instance):
    """Ways to reach an instance, the direct one first."""
    addresses = []
    mapped = (instance.get("ports") or {}).get("22/tcp")
    if mapped and instance.get("public_ipaddr"):
        addresses.append((instance["public_ipaddr"].strip(), int(mapped[0]["HostPort"])))
    if instance.get("ssh_host") and instance.get("ssh_port"):
        addresses.append((instance["ssh_host"], int(instance["ssh_port"])))
    return addresses

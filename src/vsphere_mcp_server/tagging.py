"""Read-only CIS tagging queries using the existing authenticated REST client."""

from concurrent.futures import ThreadPoolExecutor

from .identifiers import url_part


class TaggingClient:
    """Resolve tag/category names without persisting metadata across vCenters."""

    ROOT = "com/vmware/cis/tagging"
    TAG_ID_PREFIX = "urn:vmomi:InventoryServiceTag:"
    # The API has no bulk read, so details take one request per tag. Kept
    # below the connection pool size of requests (10).
    MAX_PARALLEL = 8

    def __init__(self, client):
        self.client = client
        self._categories = {}

    def _get(self, path):
        # A missing/unsupported tagging endpoint must not look like no tags.
        return self.client.get(path, allow_missing=False)["value"]

    def _category(self, category_id):
        if category_id not in self._categories:
            self._categories[category_id] = self._get(
                f"{self.ROOT}/category/id:{url_part(category_id)}")
        return self._categories[category_id]

    def _parallel(self, fn, items):
        """Map fn over items with bounded concurrency, keeping their order."""
        items = list(items)
        if len(items) < 2:
            return [fn(item) for item in items]
        with ThreadPoolExecutor(max_workers=self.MAX_PARALLEL) as pool:
            return list(pool.map(fn, items))

    def list_categories(self):
        ids = self._get(f"{self.ROOT}/category")
        return [dict(category, id=cid)
                for cid, category in zip(ids, self._parallel(self._category, ids))]

    @staticmethod
    def _resolve(rows, selector, kind):
        by_id = [row for row in rows if row['id'] == selector]
        matches = by_id or [row for row in rows
                            if row['name'].casefold() == selector.casefold()]
        if not matches:
            raise ValueError(f"{kind} '{selector}' not found or not readable")
        if len(matches) > 1:
            ids = ', '.join(row['id'] for row in matches)
            raise ValueError(f"{kind} '{selector}' is ambiguous ({ids}); use an ID")
        return matches[0]

    def _tags(self, tag_ids):
        tags = self._parallel(
            lambda tid: dict(self._get(f"{self.ROOT}/tag/id:{url_part(tid)}"), id=tid),
            tag_ids)
        # Fetch each category once, before the rows look it up in the cache.
        self._parallel(self._category, dict.fromkeys(t['category_id'] for t in tags))
        for tag in tags:
            tag['category_name'] = self._category(tag['category_id'])['name']
        return tags

    def list_tags(self, category=None):
        if category is None:
            return self._tags(self._get(f"{self.ROOT}/tag"))
        category_id = self._resolve(self.list_categories(), category, 'Category')['id']
        return self._tags(self.client.post(
            f"{self.ROOT}/tag/id:{url_part(category_id)}"
            '?~action=list-tags-for-category', {'category_id': category_id})['value'])

    def _find_tag(self, selector, category):
        if category is None and selector.startswith(self.TAG_ID_PREFIX):
            return self._tags([selector])[0]
        return self._resolve(self.list_tags(category), selector, 'Tag')

    def get_vm_tags(self, vm_id):
        if not vm_id.startswith('vm-'):
            vms = self._get('vcenter/vm')
            rows = [dict(vm, id=vm['vm']) for vm in vms]
            vm_id = self._resolve(rows, vm_id, 'VM')['id']
        else:
            # Validate the VM exists and is visible before querying associations.
            self._get(f"vcenter/vm/{url_part(vm_id)}")
        ids = self.client.post(
            f"{self.ROOT}/tag-association?~action=list-attached-tags",
            {'object_id': {'type': 'VirtualMachine', 'id': vm_id}})['value']
        return {'vm_id': vm_id, 'tags': self._tags(ids)}

    def list_vms_by_tag(self, tag, category=None):
        resolved = self._find_tag(tag, category)
        objects = self.client.post(
            f"{self.ROOT}/tag-association/id:{url_part(resolved['id'])}"
            '?~action=list-attached-objects')['value']
        vm_ids = {obj['id'] for obj in objects if obj['type'] == 'VirtualMachine'}
        if not vm_ids:
            return {'tag': resolved, 'vms': []}
        # One inventory query, rather than one request per attached VM.
        vms = self._get('vcenter/vm')
        return {'tag': resolved, 'vms': [vm for vm in vms if vm['vm'] in vm_ids]}

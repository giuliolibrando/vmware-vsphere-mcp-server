"""Read-only CIS tagging queries using the existing authenticated REST client."""

from urllib.parse import quote


class TaggingClient:
    """Resolve tag/category names without persisting metadata across vCenters."""

    ROOT = "com/vmware/cis/tagging"

    def __init__(self, client):
        self.client = client
        self._categories = {}

    def _get(self, path):
        # A missing/unsupported tagging endpoint must not look like no tags.
        return self.client.get(path, allow_missing=False)["value"]

    def _category(self, category_id):
        if category_id not in self._categories:
            self._categories[category_id] = self._get(
                f"{self.ROOT}/category/id:{quote(category_id, safe='')}")
        return self._categories[category_id]

    def list_categories(self):
        return [dict(self._category(cid), id=cid)
                for cid in self._get(f"{self.ROOT}/category")]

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

    def _tag(self, tag_id):
        tag = dict(self._get(f"{self.ROOT}/tag/id:{quote(tag_id, safe='')}"), id=tag_id)
        tag['category_name'] = self._category(tag['category_id'])['name']
        return tag

    def list_tags(self, category=None):
        category_id = None
        if category is not None:
            category_id = self._resolve(self.list_categories(), category, 'Category')['id']
        tags = [self._tag(tid) for tid in self._get(f"{self.ROOT}/tag")]
        return [tag for tag in tags
                if category_id is None or tag['category_id'] == category_id]

    def get_vm_tags(self, vm_id):
        if not vm_id.startswith('vm-'):
            vms = self._get('vcenter/vm')
            rows = [dict(vm, id=vm['vm']) for vm in vms]
            vm_id = self._resolve(rows, vm_id, 'VM')['id']
        else:
            # Validate the VM exists and is visible before querying associations.
            self._get(f"vcenter/vm/{quote(vm_id, safe='')}")
        ids = self.client.post(
            f"{self.ROOT}/tag-association?~action=list-attached-tags",
            {'object_id': {'type': 'VirtualMachine', 'id': vm_id}})['value']
        return {'vm_id': vm_id, 'tags': [self._tag(tid) for tid in ids]}

    def list_vms_by_tag(self, tag, category=None):
        resolved = self._resolve(self.list_tags(category), tag, 'Tag')
        objects = self.client.post(
            f"{self.ROOT}/tag-association/id:{quote(resolved['id'], safe='')}"
            '?~action=list-attached-objects')['value']
        vm_ids = {obj['id'] for obj in objects if obj['type'] == 'VirtualMachine'}
        if not vm_ids:
            return {'tag': resolved, 'vms': []}
        # One inventory query, rather than one request per attached VM.
        vms = self._get('vcenter/vm')
        return {'tag': resolved, 'vms': [vm for vm in vms if vm['vm'] in vm_ids]}

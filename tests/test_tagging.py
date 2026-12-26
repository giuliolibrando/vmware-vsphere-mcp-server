"""Offline behavior tests; runnable with unittest without MCP dependencies."""
import unittest
from unittest.mock import Mock

from vsphere_mcp_server.tagging import TaggingClient

ROOT = TaggingClient.ROOT


class TaggingTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.data = {
            f'{ROOT}/category': ['c1', 'c2'],
            f'{ROOT}/category/id:c1': {'name': 'Environment', 'cardinality': 'SINGLE'},
            f'{ROOT}/category/id:c2': {'name': 'Application', 'cardinality': 'MULTIPLE'},
            f'{ROOT}/tag': ['t1', 't2'],
            f'{ROOT}/tag/id:t1': {'name': 'Production', 'category_id': 'c1'},
            f'{ROOT}/tag/id:t2': {'name': 'Production', 'category_id': 'c2'},
            'vcenter/vm': [
                {'vm': 'vm-1', 'name': 'Web'},
                {'vm': 'vm-2', 'name': 'DB'}],
            'vcenter/vm/vm-1': {'name': 'Web'},
        }
        self.client.get.side_effect = lambda path, **kw: {'value': self.data[path]}
        self.tags = TaggingClient(self.client)

    def test_categories_include_metadata_and_ids(self):
        rows = self.tags.list_categories()
        self.assertEqual(rows[0], {'id': 'c1', 'name': 'Environment', 'cardinality': 'SINGLE'})
        for call in self.client.get.call_args_list:
            self.assertEqual(call.kwargs, {'allow_missing': False})

    def test_category_filter_by_name_and_id(self):
        for selector in ('environment', 'c1'):
            rows = self.tags.list_tags(selector)
            self.assertEqual([tag['id'] for tag in rows], ['t1'])
            self.assertEqual(rows[0]['category_name'], 'Environment')

    def test_missing_and_ambiguous_category(self):
        with self.assertRaisesRegex(ValueError, 'not found'):
            self.tags.list_tags('Missing')
        self.data[f'{ROOT}/category/id:c2']['name'] = 'Environment'
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.tags.list_tags('Environment')

    def test_vm_name_resolves_and_tag_details_are_enriched(self):
        self.client.post.return_value = {'value': ['t1']}
        result = self.tags.get_vm_tags('WEB')
        self.assertEqual(result['vm_id'], 'vm-1')
        self.assertEqual(result['tags'][0]['category_name'], 'Environment')
        self.client.post.assert_called_once_with(
            f'{ROOT}/tag-association?~action=list-attached-tags',
            {'object_id': {'type': 'VirtualMachine', 'id': 'vm-1'}})

    def test_duplicate_vm_names_rejected(self):
        self.data['vcenter/vm'][1]['name'] = 'Web'
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.tags.get_vm_tags('Web')
        self.client.post.assert_not_called()

    def test_unknown_vm_rejected(self):
        with self.assertRaisesRegex(ValueError, 'not found'):
            self.tags.get_vm_tags('missing')
        self.client.post.assert_not_called()

    def test_vm_without_visible_tags(self):
        self.client.post.return_value = {'value': []}
        self.assertEqual(self.tags.get_vm_tags('vm-1'), {'vm_id': 'vm-1', 'tags': []})
        self.client.get.assert_called_once_with('vcenter/vm/vm-1', allow_missing=False)

    def test_duplicate_tag_requires_category_or_id(self):
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.tags.list_vms_by_tag('Production')
        self.client.post.assert_not_called()

    def test_tag_query_excludes_other_object_types_and_hidden_vms(self):
        self.client.post.return_value = {'value': [
            {'type': 'VirtualMachine', 'id': 'vm-1'},
            {'type': 'VirtualMachine', 'id': 'vm-hidden'},
            {'type': 'HostSystem', 'id': 'host-1'}]}
        result = self.tags.list_vms_by_tag('production', category='Environment')
        self.assertEqual(result['vms'], [{'vm': 'vm-1', 'name': 'Web'}])
        self.client.post.assert_called_once_with(
            f'{ROOT}/tag-association/id:t1?~action=list-attached-objects')

    def test_empty_associations_do_not_fetch_inventory(self):
        self.client.post.return_value = {'value': []}
        self.assertEqual(self.tags.list_vms_by_tag('t1')['vms'], [])
        self.assertNotIn('vcenter/vm', [c.args[0] for c in self.client.get.call_args_list])

    def test_permission_or_endpoint_error_propagates(self):
        self.client.get.side_effect = ConnectionError('403 Forbidden')
        with self.assertRaisesRegex(ConnectionError, '403'):
            self.tags.list_categories()

    def test_ids_are_url_encoded(self):
        self.data[f'{ROOT}/tag'] = ['urn:vmomi:Tag:123/456']
        self.data[f'{ROOT}/tag/id:urn%3Avmomi%3ATag%3A123%2F456'] = {
            'name': 'Tagged', 'category_id': 'c1'}
        self.client.post.return_value = {'value': []}
        self.tags.list_vms_by_tag('urn:vmomi:Tag:123/456')
        self.client.post.assert_called_once_with(
            f'{ROOT}/tag-association/id:urn%3Avmomi%3ATag%3A123%2F456'
            '?~action=list-attached-objects')


if __name__ == '__main__':
    unittest.main()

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
        self.attached = []
        self.client.post.side_effect = self._post
        self.tags = TaggingClient(self.client)

    def _post(self, path, data=None):
        if path.endswith('?~action=list-tags-for-category'):
            category_id = path.split('id:')[1].split('?')[0]
            return {'value': [tid for tid in self.data[f'{ROOT}/tag']
                              if self.data[f'{ROOT}/tag/id:{tid}']['category_id'] == category_id]}
        return {'value': self.attached}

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
        self.attached = ['t1']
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
        self.attached = []
        self.assertEqual(self.tags.get_vm_tags('vm-1'), {'vm_id': 'vm-1', 'tags': []})
        self.client.get.assert_called_once_with('vcenter/vm/vm-1', allow_missing=False)

    def test_duplicate_tag_requires_category_or_id(self):
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.tags.list_vms_by_tag('Production')
        self.client.post.assert_not_called()

    def test_tag_query_excludes_other_object_types_and_hidden_vms(self):
        self.attached = [
            {'type': 'VirtualMachine', 'id': 'vm-1'},
            {'type': 'VirtualMachine', 'id': 'vm-hidden'},
            {'type': 'HostSystem', 'id': 'host-1'}]
        result = self.tags.list_vms_by_tag('production', category='Environment')
        self.assertEqual(result['vms'], [{'vm': 'vm-1', 'name': 'Web'}])
        self.client.post.assert_called_with(
            f'{ROOT}/tag-association/id:t1?~action=list-attached-objects')

    def test_empty_associations_do_not_fetch_inventory(self):
        self.attached = []
        self.assertEqual(self.tags.list_vms_by_tag('t1')['vms'], [])
        self.assertNotIn('vcenter/vm', [c.args[0] for c in self.client.get.call_args_list])

    def test_permission_or_endpoint_error_propagates(self):
        self.client.get.side_effect = ConnectionError('403 Forbidden')
        with self.assertRaisesRegex(ConnectionError, '403'):
            self.tags.list_categories()

    def test_malformed_ids_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'invalid vSphere identifier'):
            self.tags.get_vm_tags('vm-1/power/stop?x=')
        with self.assertRaisesRegex(ValueError, 'invalid vSphere identifier'):
            self.tags.list_vms_by_tag(f'{TaggingClient.TAG_ID_PREFIX}1/../x')
        self.client.get.assert_not_called()
        self.client.post.assert_not_called()

    def test_category_filter_only_reads_that_category_s_tags(self):
        self.tags.list_tags('Environment')
        paths = [c.args[0] for c in self.client.get.call_args_list]
        self.assertIn(f'{ROOT}/tag/id:t1', paths)
        self.assertNotIn(f'{ROOT}/tag/id:t2', paths)
        self.client.post.assert_called_once_with(
            f'{ROOT}/tag/id:c1?~action=list-tags-for-category', {'category_id': 'c1'})

    def test_tag_id_is_read_directly(self):
        tag_id = f'{TaggingClient.TAG_ID_PREFIX}1234-5678:GLOBAL'
        self.data[f'{ROOT}/tag/id:{tag_id}'] = {'name': 'Direct', 'category_id': 'c1'}
        self.assertEqual(self.tags.list_vms_by_tag(tag_id)['tag']['name'], 'Direct')
        self.assertEqual([c.args[0] for c in self.client.get.call_args_list],
                         [f'{ROOT}/tag/id:{tag_id}', f'{ROOT}/category/id:c1'])

    def test_many_tags_keep_order_and_read_each_category_once(self):
        ids = [f't{i}' for i in range(100)]
        self.data[f'{ROOT}/tag'] = ids
        for tid in ids:
            self.data[f'{ROOT}/tag/id:{tid}'] = {'name': tid, 'category_id': 'c1'}
        self.assertEqual([t['id'] for t in self.tags.list_tags()], ids)
        paths = [c.args[0] for c in self.client.get.call_args_list]
        self.assertEqual(paths.count(f'{ROOT}/category/id:c1'), 1)

    def test_failed_tag_read_is_an_error(self):
        del self.data[f'{ROOT}/tag/id:t2']
        with self.assertRaises(KeyError):
            self.tags.list_tags()


if __name__ == '__main__':
    unittest.main()

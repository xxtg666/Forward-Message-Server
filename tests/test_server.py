import unittest
import json
import os
import tempfile
from unittest.mock import patch

import server


class NestedForwardProcessingTests(unittest.TestCase):
    def test_upload_route_persists_nested_local_url_and_queues_download(self):
        upload_data = {
            'data': {
                'messages': [
                    {
                        'message_id': 1,
                        'time': 1_632_825_600,
                        'sender': {'user_id': '10001', 'nickname': 'tester'},
                        'message': [
                            {
                                'type': 'forward',
                                'data': {
                                    'content': [
                                        {
                                            'time': 1_632_825_600,
                                            'sender': {
                                                'user_id': '20002',
                                                'nickname': 'nested',
                                            },
                                            'message': [
                                                {
                                                    'type': 'image',
                                                    'data': {
                                                        'url': 'https://upstream.example/nested.png'
                                                    },
                                                }
                                            ],
                                        }
                                    ]
                                },
                            }
                        ],
                    }
                ]
            }
        }

        with tempfile.TemporaryDirectory() as data_folder:
            with (
                patch.object(server, 'DATA_FOLDER', data_folder),
                patch.object(server, 'save_id_mapping') as save_mapping,
                patch.object(server.threading, 'Thread') as thread_class,
                patch.object(
                    server.uuid,
                    'uuid4',
                    side_effect=['chat-uuid', 'image-uuid'],
                ),
            ):
                response = server.app.test_client().post(
                    '/upload/original-id', json=upload_data
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['chat_uuid'], 'chat-uuid')
                save_mapping.assert_called_once_with('original-id', 'chat-uuid')
                thread_class.assert_called_once_with(
                    target=server.process_download_tasks,
                    args=([('https://upstream.example/nested.png', 'image-uuid')],),
                    daemon=True,
                )
                thread_class.return_value.start.assert_called_once_with()

                with open(
                    os.path.join(data_folder, 'chat-uuid.json'),
                    'r',
                    encoding='utf-8',
                ) as saved_file:
                    saved_data = json.load(saved_file)

        nested_node = saved_data[0]['message'][0]['data']['content'][0]
        self.assertEqual(set(nested_node), set(saved_data[0]))
        self.assertEqual(
            set(nested_node),
            {'id', 'nickname', 'avatar', 'message', 'timestamp'},
        )
        self.assertEqual(nested_node['nickname'], 'nested')
        self.assertEqual(
            nested_node['avatar'],
            server.QQ_AVATAR_URL_TEMPLATE.format(user_id='20002'),
        )
        self.assertEqual(
            nested_node['message'][0]['data']['url'],
            f'{server.SERVER_URL}/image/image-uuid',
        )
        self.assertEqual(
            nested_node['timestamp'], server.format_timestamp(1_632_825_600)
        )

    def test_nested_forward_images_are_localized_and_times_are_formatted(self):
        original_items = [
            {
                'type': 'forward',
                'data': {
                    'content': [
                        {
                            'message_id': 10,
                            'time': 1_632_825_600,
                            'message': [
                                {
                                    'type': 'image',
                                    'data': {
                                        'url': 'https://upstream.example/first.png',
                                        'summary': 'first image',
                                    },
                                },
                                {
                                    'type': 'forward',
                                    'data': {
                                        'content': [
                                            {
                                                'time': '1632825600',
                                                'content': [
                                                    {
                                                        'type': 'image',
                                                        'data': {
                                                            'url': 'https://upstream.example/second.jpg'
                                                        },
                                                    }
                                                ],
                                            }
                                        ]
                                    },
                                },
                            ],
                        }
                    ]
                },
            }
        ]
        download_tasks = []

        with patch.object(
            server.uuid,
            'uuid4',
            side_effect=['first-uuid', 'second-uuid'],
        ):
            processed = server.process_message_items(original_items, download_tasks)

        first_node = processed[0]['data']['content'][0]
        first_image = first_node['message'][0]
        second_node = first_node['message'][1]['data']['content'][0]
        second_image = second_node['message'][0]
        expected_time = server.format_timestamp(1_632_825_600)

        expected_keys = {'id', 'nickname', 'avatar', 'message', 'timestamp'}
        self.assertEqual(set(first_node), expected_keys)
        self.assertEqual(set(second_node), expected_keys)
        self.assertEqual(first_node['id'], '10')
        self.assertEqual(first_node['timestamp'], expected_time)
        self.assertEqual(second_node['timestamp'], expected_time)
        self.assertEqual(
            first_image['data']['url'],
            f'{server.SERVER_URL}/image/first-uuid',
        )
        self.assertEqual(first_image['data']['summary'], 'first image')
        self.assertEqual(
            second_image['data']['url'],
            f'{server.SERVER_URL}/image/second-uuid',
        )
        self.assertEqual(
            download_tasks,
            [
                ('https://upstream.example/first.png', 'first-uuid'),
                ('https://upstream.example/second.jpg', 'second-uuid'),
            ],
        )

        # 处理过程不应修改 Flask 收到的原始请求对象。
        self.assertEqual(
            original_items[0]['data']['content'][0]['time'],
            1_632_825_600,
        )
        self.assertEqual(
            original_items[0]['data']['content'][0]['message'][0]['data']['url'],
            'https://upstream.example/first.png',
        )

    def test_empty_image_url_is_preserved_without_a_download_task(self):
        tasks = []
        items = [{'type': 'image', 'data': {'url': '', 'summary': 'missing'}}]

        processed = server.process_message_items(items, tasks)

        self.assertEqual(processed, items)
        self.assertEqual(tasks, [])

    def test_image_urls_are_made_absolute_at_every_depth(self):
        chat_data = [
            {
                'message': [
                    {
                        'type': 'forward',
                        'data': {
                            'content': [
                                {
                                    'message': [
                                        {
                                            'type': 'image',
                                            'data': {'url': '/image/nested-uuid'},
                                        }
                                    ]
                                }
                            ]
                        },
                    }
                ]
            }
        ]

        server.make_image_urls_absolute(chat_data)

        nested_url = chat_data[0]['message'][0]['data']['content'][0][
            'message'
        ][0]['data']['url']
        self.assertEqual(nested_url, f'{server.SERVER_URL}/image/nested-uuid')

    def test_millisecond_timestamp_uses_the_same_output_format(self):
        seconds = server.format_timestamp(1_632_825_600)
        milliseconds = server.format_timestamp(1_632_825_600_000)

        self.assertEqual(milliseconds, seconds)
        self.assertRegex(seconds, r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$')


if __name__ == '__main__':
    unittest.main()

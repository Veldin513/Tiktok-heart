"""Synthetic inbox and delivery responses for offline worker tests."""
import json


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def field(number, value):
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return varint((number << 3) | 2) + varint(len(value)) + value
    return varint(number << 3) + varint(value)


def request(*, sequence=42, client='client-test', text='hello'):
    body = field(1, 'conversation-test') + field(4, json.dumps({'text': text})) + field(8, client)
    return field(1, 100) + field(2, sequence) + field(8, field(100, body))


def response(*, sequence=42, client='client-test', server_id=987654, status=0, check_code=0, response_code=0):
    body = field(1, server_id) + field(3, status) + field(4, client) + field(5, check_code)
    return field(1, 100) + field(2, sequence) + field(3, response_code) + field(6, field(100, body))


def seed_inbox(page, *, title='ᵉʳ.ᵐⁱⁿᵉ', preview='Alice liked a video', handle='recipient', duplicate=False):
    page.set_content('''
      <div hidden data-e2e="inbox-list-item"><a data-e2e="inbox-title">ᵉʳ.ᵐⁱⁿᵉ</a> followed you</div>
      <div data-e2e="dm-new-chatbox"><div id="rows"></div><div id="thread"></div></div>
      <script>window.opened = 0;</script>
    ''')
    page.evaluate('''({title, preview, handle, duplicate}) => {
      for (let i=0;i<(duplicate ? 2 : 1);i++) {
        const row=document.createElement('div');
        row.setAttribute('data-e2e','dm-new-conversation-item');
        const name=document.createElement('p');
        name.setAttribute('data-e2e','dm-new-conversation-nickname');
        name.textContent=title;
        const message=document.createElement('p'); message.textContent=preview;
        row.append(name,message); document.querySelector('#rows').append(row);
        row.onclick=()=>{
          window.opened++;
          document.querySelector('#thread').innerHTML='<p data-e2e="chat-uniqueid"></p>' +
            '<div class="public-DraftEditor-content" contenteditable="true"></div>';
          document.querySelector('[data-e2e="chat-uniqueid"]').textContent='@'+handle;
        };
      }
    }''', {'title': title, 'preview': preview, 'handle': handle, 'duplicate': duplicate})

"""Run the actual refresh function against an isolated dialog DOM stub."""
import shutil, subprocess, unittest
from pathlib import Path

class PreviewRefreshTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js required')
    def test_open_preview_refreshes_without_reopening_dialog(self):
        source=(Path(__file__).resolve().parents[1]/'static/app.js').read_text()
        function=source.split('function refreshOpenEventPreview() {',1)[1].split('async function loadEventRecognition',1)[0]
        script='''const assert=require('node:assert/strict');
let openEventId='target';
let state={events:[{id:'other',customer_notice:{message:'wrong'}},{id:'target',customer_notice:{message:'full ID'}}]};
const preview={innerHTML:'old'}, dialog={open:true};
const $=id=>id==='detail-dialog'?dialog:preview;
const renderCustomerMarkdown=text=>text;
function refreshOpenEventPreview() {'''+function+'''
refreshOpenEventPreview(); assert.equal(preview.innerHTML,'full ID');
dialog.open=false; state.events[1].customer_notice.message='new';
refreshOpenEventPreview(); assert.equal(preview.innerHTML,'full ID');
dialog.open=true; openEventId=null;
refreshOpenEventPreview(); assert.equal(preview.innerHTML,'full ID');
'''
        subprocess.run(['node','-e',script],check=True,capture_output=True,text=True)

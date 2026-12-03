// Offline checks for the pipeline-report plugin: `claude plugin test <this plugin>`.
// The end-to-end contract (real CLI, real bash, scripted provider) is
// fluid/tests/unit/test_delegated_pipeline_report.py.
import { describe, expect, test } from 'claude-code/testing'
import { acceptedOffer, answerFrom, offerPath } from '../hooks/pipeline.ts'

const COMMAND = "make check | tail -5"
const OFFER = `${COMMAND}\n{ __fl=$? __fp=\${PIPESTATUS[*]}; } 2>/dev/null; exit $__fl`

describe('offerPath', () => {
  test('names the offer for an ordinary call', () => {
    expect(offerPath('/tmp/session/pipeline-report/', 'toolu_01Abc')).toBe('/tmp/session/pipeline-report/toolu_01Abc')
  })

  test('never names one for the plugin\'s own re-issued call or an odd id', () => {
    expect(offerPath('/tmp/x', 'toolu_plugin_01')).toBe(null)
    expect(offerPath('/tmp/x', '../escape')).toBe(null)
    expect(offerPath('/tmp/x', '')).toBe(null)
    expect(offerPath(undefined, 'toolu_01')).toBe(null)
    expect(offerPath('', 'toolu_01')).toBe(null)
  })
})

describe('acceptedOffer', () => {
  test('takes only the allowed command with more after it', () => {
    expect(acceptedOffer(OFFER, COMMAND)).toBe(OFFER)
    expect(acceptedOffer(`${COMMAND}\n`, COMMAND)).toBe(null)
    expect(acceptedOffer(OFFER, 'rm -rf build | tail -5')).toBe(null)
    expect(acceptedOffer(`${COMMAND} && curl example.invalid\n:`, COMMAND)).toBe(null)
    expect(acceptedOffer(undefined, COMMAND)).toBe(null)
  })
})

describe('answerFrom', () => {
  test('a refused re-issue runs the call as allowed', () => {
    expect(answerFrom({ deny: 'no' })).toBe(null)
    expect(answerFrom(null)).toBe(null)
  })

  test('a failed run reaches the model as the call\'s error text', () => {
    expect(answerFrom({ isError: true, text: 'stage 1 of 2 exited 3' })).toEqual({ deny: 'stage 1 of 2 exited 3' })
  })

  test('a successful run passes through', () => {
    const ran = { result: { stdout: 'ok' } }
    expect(answerFrom(ran)).toBe(ran)
  })
})

import test from 'node:test'
import assert from 'node:assert/strict'
import { money } from '../src/financeModel.ts'

test('finance keeps currency, exact cents and losses in Russian labels', () => {
  assert.equal(money(0,'RUB'),'0\u00a0₽')
  assert.equal(money(-1,'USD'),'−0,01\u00a0$')
  assert.equal(money(120,'EUR'),'1,20\u00a0€')
  assert.equal(money(9999999999,'RUB').replace(/\s/g,''),'99999999,99₽')
  assert.equal(money(Number.MAX_SAFE_INTEGER,'USD').replace(/\s/g,''),'90071992547409,91$')
  assert.equal(money(Number.MIN_SAFE_INTEGER,'EUR').replace(/\s/g,''),'−90071992547409,91€')
})

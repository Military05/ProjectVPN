import test from 'node:test'
import assert from 'node:assert/strict'
import { stateOf, expiredPromise, formatDate } from '../src/model.ts'

const today = '2026-01-03'
const bill = { due_on: '2026-01-01', promised_on: '2026-01-04', paid_on: null }
test('a later promise does not erase the debt', () => {
  assert.equal(stateOf(bill, today), 'overdue')
  assert.equal(expiredPromise(bill, today), false)
  assert.equal(expiredPromise(bill, '2026-01-05'), true)
})
test('overdue starts on the day after the due date', () => {
  assert.equal(stateOf(bill, bill.due_on), 'unpaid')
  assert.equal(stateOf({ ...bill, due_on:null }, today), 'unpaid')
})
test('payment and cancellation override lateness', () => {
  const paid = {...bill, paid_on:today}
  assert.equal(stateOf(paid, today), 'paid')
  assert.equal(stateOf({...paid, order_state:'cancelled'}, today), 'cancelled')
  assert.equal(expiredPromise(paid, '2027-01-01'), false)
})
test('date-only values do not shift by timezone', () => {
  assert.equal(formatDate('2026-08-03'), '03.08.2026')
  assert.equal(formatDate(null), '—')
})

test('deleted bills never show late dates, even for cancelled or previously paid orders', () => {
  const later = '2026-01-05'
  for (const [extra, expected] of [
    [{}, 'overdue'],
    [{due_on:null}, 'unpaid'],
    [{paid_on:today}, 'paid'],
    [{order_state:'cancelled', paid_on:today}, 'cancelled'],
  ]) {
    const deleted = {...bill, ...extra, deleted:true}
    assert.equal(stateOf(deleted, later), 'deleted')
    assert.equal(expiredPromise(deleted, later), false)
    const restored = {...deleted, deleted:false}
    assert.equal(stateOf(restored, later), expected)
    assert.equal(expiredPromise(restored, later), expected === 'overdue' || expected === 'unpaid')
  }
})

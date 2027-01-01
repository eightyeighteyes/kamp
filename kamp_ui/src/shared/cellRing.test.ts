import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ringStep } from './cellRing.ts'

const cells = ['a', 'b', 'c']

test('the ring steps to the neighbour in the order given', () => {
  assert.equal(ringStep(cells, 'a', 1), 'b')
  assert.equal(ringStep(cells, 'c', -1), 'b')
})

test('there is no step past an end, so the key can go to what comes after', () => {
  assert.equal(ringStep(cells, 'c', 1), null)
  assert.equal(ringStep(cells, 'a', -1), null)
})

test('a cell that is not in the ring goes nowhere', () => {
  assert.equal(ringStep(cells, 'x', 1), null)
  assert.equal(ringStep(cells, 'x', -1), null)
  assert.equal(ringStep([], null, 1), null)
})

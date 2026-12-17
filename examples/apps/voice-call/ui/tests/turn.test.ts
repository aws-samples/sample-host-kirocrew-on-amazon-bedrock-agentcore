import { describe, expect, it } from 'vitest'
import { turnWait } from '../src/text'

describe('end of turn', () => {
  it('sends a finished sentence quickly', () => {
    expect(turnWait('帮我查一下明天的天气。', 2500)).toBe(1200)
    expect(turnWait('Quanto custa?', 2500)).toBe(1200)
  })
  it('waits longer when trailing off', () => {
    expect(turnWait('我觉得这个方案，然后', 2500)).toBe(5000)
    expect(turnWait('还有一件事，', 2500)).toBe(5000)
  })
  it('keeps the normal wait otherwise', () => {
    expect(turnWait('明天去沙田', 2500)).toBe(2500)
  })
})

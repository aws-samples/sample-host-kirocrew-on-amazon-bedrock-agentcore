import { describe, expect, it } from 'vitest'
import { foreignPart, withFollow } from '../src/engine'

describe('recognition follows the taught language', () => {
  it('adds the followed language once', () => {
    expect(withFollow('zh-CN', 'pt-BR')).toBe('zh-CN,pt-BR')
    expect(withFollow('zh-CN,pt-BR', 'pt-BR')).toBe('zh-CN,pt-BR')
    expect(withFollow('zh-CN', '')).toBe('zh-CN')
  })
  it('picks only the lesson lines', () => {
    const r = '对，café 就是咖啡。下一句是问多少钱：Quanto custa? 意思是这个多少钱。'
    expect(foreignPart(r)).toContain('Quanto custa')
    expect(foreignPart('好的，我们继续。')).toBe('')
  })
})

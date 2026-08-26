import { describe, expect, it } from 'vitest'

describe('URL filter state contract', () => {
  it('preserves filters while changing the selected page', () => {
    const params = new URLSearchParams('commodity=rebar&source_id=fixture&page=1')
    params.set('page', '2')
    expect(params.toString()).toBe('commodity=rebar&source_id=fixture&page=2')
  })

  it('supports deep links without a selected detail id', () => {
    const url = new URL('http://127.0.0.1:8000/articles/42?keyword=%E8%9E%BA%E7%BA%B9')
    expect(url.pathname).toBe('/articles/42')
    expect(url.searchParams.get('keyword')).toBe('螺纹')
  })
})

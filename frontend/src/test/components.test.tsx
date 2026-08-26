import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { OfflinePage } from '../components'

describe('shared states', () => {
  it('explains how to recover when the API is offline', () => {
    const onRetry = vi.fn()
    render(<OfflinePage onRetry={onRetry} />)

    expect(screen.getByText('后端离线')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重新连接' })).toBeInTheDocument()
  })
})

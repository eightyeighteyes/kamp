// KAMP-867: registry Engine for the Lazerface background (see lazerfaceSpec.ts).

import React from 'react'
import type { NowPlayingEngineProps } from '../registry'
import { ShaderCanvas } from '../webgl/ShaderCanvas'
import { LAZERFACE_SPEC } from './lazerfaceSpec'

export function LazerfaceCanvas(props: NowPlayingEngineProps): React.JSX.Element {
  return <ShaderCanvas spec={LAZERFACE_SPEC} {...props} />
}

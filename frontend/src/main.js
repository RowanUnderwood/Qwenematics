import { mount } from 'svelte'
import App from './App.svelte'
import Viewer from './components/Viewer.svelte'
import './app.css'

// #viewer=mister|reimagine is the pop-out viewer window: just the live image, no tabs.
const viewer = location.hash.match(/^#viewer=(mister|reimagine)$/)
mount(viewer ? Viewer : App, { target: document.getElementById('app'), props: viewer ? { kind: viewer[1] } : {} })

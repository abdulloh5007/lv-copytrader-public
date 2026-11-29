import './styles/tokens.css';
import './styles/base.css';

import { createRoot } from 'react-dom/client';
import Performance from './pages/Performance';

const root = document.getElementById('root');
if (!root) throw new Error('Performance root is missing.');

createRoot(root).render(<Performance />);

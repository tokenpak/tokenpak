import { Block, TokenPak } from '../src';

describe('ordered content budget', () => {
  test('drops latest blocks of each tier, even for repeated references', () => {
    const shared = new Block({ type: 'knowledge', id: 'dup', content: 'shared', priority: 'low', tokens: 1 });
    const pack = new TokenPak({ budget: 3 });
    pack.add(shared);
    pack.add({ type: 'knowledge', id: 'medium', content: 'm', priority: 'medium', tokens: 1 });
    pack.add(shared);
    pack.add({ type: 'knowledge', id: 'cache', content: 'c', priority: 'internal', tokens: 1 });
    pack.add({ type: 'instructions', id: 'policy', content: 'p', priority: 'critical', tokens: 1 });
    const result = pack.compile();
    expect(result.toJSON().blocks.map(b => b.id)).toEqual(['dup', 'medium', 'policy']);
    expect(result.totalTokens).toBe(3);
    expect(pack.blockCount).toBe(5);
    expect(pack.totalTokens).toBe(5);
  });
  test('does not drop a late protected block when many earlier ones do not fit', () => {
    const pack = new TokenPak({ budget: 1 });
    for (let i = 0; i < 2000; i++) {
      pack.add({type:'knowledge',id:String(i),content:'text',priority:'low',tokens:1});
    }
    pack.add({type:'instructions',id:'keep',content:'required',priority:'critical',tokens:2});
    expect(pack.compile().toJSON().blocks.map(b => b.id)).toEqual(['keep']);
    expect(pack.blockCount).toBe(2001);
  });
});

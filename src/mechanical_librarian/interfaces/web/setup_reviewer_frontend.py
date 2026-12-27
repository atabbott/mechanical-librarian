"""The setup walkthrough's AI advice step: one key box for any service.

`setup_frontend.SETUP_JS` concatenates this source between its shared helpers
(`api`, `card`, `error`, `mutate`, `load`, `render`) and the steps after it, so
it runs in that one script's scope and defines `renderReviewer` for `render`
and `reviewerPreset` for the Start summary.
"""

from __future__ import annotations

SETUP_REVIEWER_JS = r"""// The service a pasted key is for, by its prefix alone. The server decides
// (`recognised_engine`); this mirrors it only for the hint.
const keyService=value=>value.startsWith('sk-ant-')?'anthropic':value.startsWith('sk-or-')?'openrouter':value.startsWith('sk-')&&value.includes('T3BlbkFJ')?'openai':null;
const serviceNames={anthropic:'Anthropic',openai:'OpenAI',openrouter:'OpenRouter'};
const keyHints={anthropic:'Anthropic key. All four tasks will use Claude Sonnet.',openai:'OpenAI key. All four tasks will use GPT Luna.',openrouter:'OpenRouter key. Every task will use GPT-6 Luna, except Taste profile, which uses Claude Sonnet 5.5.'};
const keyHint=value=>!value?'Paste a key to see which service it\'s for.':keyHints[keyService(value)]||recoveryCopy('key_unrecognised');
const keyLinks=[['Anthropic','https://platform.claude.com/settings/keys'],['OpenAI','https://platform.openai.com/api-keys'],['OpenRouter','https://openrouter.ai/settings/keys']];
const tasks=['cover_observation','description_rewrite','cover_taste_build','cover_taste_judge'];
// Which preset the four tasks are on: a service's, `other` for any other
// choice, or null with none.
const reviewerPreset=(access,labs)=>{
  const lab=engine=>tasks.every(task=>labs.mappings[task]?.engine===engine&&labs.mappings[task].family===(engine==='anthropic'?'claude_sonnet':'gpt_luna'));
  if(lab('anthropic'))return 'anthropic';
  if(lab('openai'))return 'openai';
  const routed=[access.mapping,access.description_mapping,access.taste_mapping,access.judge_mapping];
  if(routed.every((mapping,index)=>mapping?.model===(index===2?'anthropic/claude-sonnet-5.5':'openai/gpt-6-luna')))return 'openrouter';
  return routed.some(Boolean)||tasks.some(task=>labs.mappings[task])?'other':null
};
const presetLines={anthropic:'Anthropic key saved. All four tasks use Claude Sonnet.',openai:'OpenAI key saved. All four tasks use GPT Luna.',openrouter:'OpenRouter key saved. Every task uses GPT-6 Luna, except Taste profile, which uses Claude Sonnet 5.5.',other:'AI advice is set up. Change its models in Settings after you start.'};
// With a key saved the step shows it, and the key box opens only after
// Replace key. Set only for the redraw after a rotated form token, so an open
// key box survives that redraw and no other.
let reviewerReplacing=false;
const renderReviewer=async()=>{
  const reopenKey=reviewerReplacing;
  reviewerReplacing=false;
  const about='An AI model can look at covers and descriptions and advise you. You still choose.';
  const later=`${about} You can set this up later in Settings.`;
  const section=card('AI advice (optional)',later);
  const intro=section.querySelector('.intro');
  const form=document.createElement('form');
  section.append(form);
  // Enter in the key box checks the key, as Check key does; the form itself
  // never submits.
  form.addEventListener('submit',event=>{
    event.preventDefault();
    if(check?.isConnected&&!check.closest('[hidden]'))check.click()
  });
  // The last button in the row a pressed button sits in: a refusal of the press
  // goes after it, so Check key and Keep current key stay together.
  const rowEnd=pressed=>pressed?.parentElement?.querySelector('.reviewer-keep')||pressed;
  // `control` is the field the refusal is about and `submitted` the button pressed.
  // A field refusal sits just above that button, between the field and it; a
  // button-only refusal sits directly under the button's row. Without either it opens the
  // form, so it is scrolled into view rather than left above a phone viewport.
  const failed=async(e,control,submitted)=>{
    // A press that got no answer may still have been saved (Settings' words).
    const code=submitted&&e.status===undefined?'no_answer':refusal(e);
    // Another tab rotated this form's token; read the state again before saying so.
    if(e.status===403&&e.message==='csrf'){
      const typed=form.querySelector('input[name="reviewer-key"]')?.value||'';
      const label=submitted?.textContent;
      // `submitted` is set only by a press, after `preset` and `entry` exist;
      // the first reads' refusal passes none and stops here.
      reviewerReplacing=Boolean(submitted&&preset&&!entry.hidden);
      // Read by this step's draw before its first await; any other draw leaves it unread.
      try{await load()}finally{reviewerReplacing=false}
      const fresh=main.querySelector('form');
      if(!fresh)return;
      // Still on this step: the fresh button asks for the press again, with
      // what was typed kept. Otherwise the step changed, said at the top.
      // A button the fresh step hides (a key was saved elsewhere) is not offered.
      const again=state?.next_step==='reviewer'?[...fresh.querySelectorAll('button')].find(action=>action.textContent===label&&!action.closest('[hidden]')):null;
      const field=fresh.querySelector('input[name="reviewer-key"]');
      if(again&&field&&typed){
        field.value=typed;
        field.dispatchEvent(new Event('input'))
      }
      const node=error(fresh,again?'csrf_renewed':code);
      if(again)rowEnd(again).after(node);
      // After the redrawn card's own focus and scroll.
      requestAnimationFrame(()=>{
        if(again?.isConnected){
          again.focus();
          again.scrollIntoView?.({block:'nearest'})
        }
        node.scrollIntoView?.({block:'nearest'})
      });
      return
    }
    const node=error(form,code,control);
    if(submitted)control?submitted.before(node):rowEnd(submitted).after(node);
    // Bring the button in first, then its alert, so both end up on screen together.
    submitted?.scrollIntoView?.({block:'nearest'});
    node.scrollIntoView?.({block:'nearest'})
  };
  let access,labs,check;
  try{[access,labs]=await Promise.all([api('/api/setup/reviewer-access'),api('/api/setup/reviewer-access/labs')])}catch(e){
    failed(e);
    return
  }
  let preset=reviewerPreset(access,labs);
  const key=input('reviewer-key','password');
  key.autocomplete='new-password';
  key.maxLength=2048;
  const keyField=field('API key from Anthropic, OpenAI or OpenRouter',key);
  const hint=document.createElement('p');
  hint.className='muted hint';
  hint.id='setup-reviewer-key-hint';
  hint.setAttribute('aria-live','polite');
  // OpenRouter's data use is said under its own hint (U4).
  const caveat=document.createElement('p');
  caveat.className='muted hint';
  caveat.id='setup-reviewer-key-caveat';
  caveat.textContent=access.data_use_caveat;
  // The key field is described by the caveat only while it is shown.
  const showHint=()=>{
    const value=key.value.trim();
    hint.textContent=keyHint(value);
    caveat.hidden=keyService(value)!=='openrouter';
    key.dataset.hint=caveat.hidden?hint.id:`${hint.id} ${caveat.id}`;
    describe(key,key.getAttribute('aria-invalid')==='true')
  };
  key.addEventListener('input',showHint);
  showHint();
  // Check key leads until a key is saved, and while one is replaced; otherwise Continue does.
  check=button('Check key');
  check.type='button';
  // The step drawn again with the key now saved: its line says what the four
  // tasks use, and Continue is next.
  const savedNow=async()=>{
    key.value='';
    await render();
    const saved=main.querySelector('[data-reviewer-configured]');
    const next=main.querySelector('.actions .primary');
    announce(saved?.textContent||'');
    requestAnimationFrame(()=>{
      saved?.scrollIntoView?.({block:'nearest'});
      next?.scrollIntoView?.({block:'nearest'});
      if(next?.isConnected)next.focus({preventScroll:true})
    })
  };
  // Set while what is saved is unknown, after a check that got no answer.
  let unsure=false;
  // Reads what is saved. Another preset than the step shows draws the step
  // again with it and returns true; otherwise the step stays, with the
  // revision the next check needs. `unsure` stays set if the read fails.
  const settle=async()=>{
    let fresh;
    try{fresh=await Promise.all([api('/api/setup/reviewer-access'),api('/api/setup/reviewer-access/labs')])}catch{return false}
    unsure=false;
    labs=fresh[1];
    if(reviewerPreset(...fresh)===preset)return false;
    await savedNow();
    return true
  };
  // Keep current key and Continue go on only once what is saved is known;
  // otherwise the step is drawn again or the press is refused under its row.
  const sure=async row=>{
    if(!unsure)return true;
    if(await settle())return false;
    if(!unsure)return true;
    form.querySelector('.error')?.remove();
    const node=error(form,'reviewer_access_unavailable');
    row.after(node);
    node.scrollIntoView?.({block:'nearest'});
    return false
  };
  check.addEventListener('click',async()=>{
    if(check.getAttribute('aria-disabled')==='true')return;
    const value=key.value.trim();
    // The refusals below name the service this key is for.
    reviewerService=serviceNames[keyService(value)]||'OpenRouter';
    check.setAttribute('aria-disabled','true');
    // Keep current key waits for the answer too.
    form.querySelector('.reviewer-keep')?.setAttribute('aria-disabled','true');
    check.setAttribute('aria-live','polite');
    check.textContent='Checking key…';
    try{
      await api('/api/setup/reviewer/key',{method:'POST',body:JSON.stringify({expected_revision:labs.revision,api_key:value}),mutation:true});
      await savedNow()
    }catch(e){
      // A check that got no answer, or was refused as stale, may have left
      // another key saved than the step shows. A lost answer reads what is
      // saved now, with the buttons still held; a refusal is said first, and
      // Keep current key or Continue reads it.
      const lost=e.status===undefined;
      if(lost||['access_changed','reviewer_access_stale'].includes(refusal(e)))unsure=true;
      if(lost&&await settle())return;
      // What was typed stays for the next press, as in Settings.
      check.removeAttribute('aria-disabled');
      form.querySelector('.reviewer-keep')?.removeAttribute('aria-disabled');
      check.textContent='Check key';
      // A refused or unrecognised key marks its field; any other refusal
      // sits under the button.
      failed(e,['invalid_key','key_unrecognised'].includes(refusal(e))?key:null,check)
    }
  });
  const links=document.createElement('details');
  links.className='reviewer-detail';
  const linksSummary=document.createElement('summary');
  linksSummary.textContent='Get a key';
  const list=document.createElement('ul');
  for(const [name,href] of keyLinks){
    const item=document.createElement('li');
    const link=document.createElement('a');
    link.href=href;
    link.target='_blank';
    link.rel='noopener noreferrer';
    link.textContent=name;
    item.append(link);
    list.append(item)
  }
  links.append(linksSummary,list);
  const checkRow=document.createElement('div');
  checkRow.className='reviewer-check';
  checkRow.append(check);
  // The key box, its hint and its button, shown until a key is saved.
  const entry=document.createElement('div');
  entry.className='reviewer-entry';
  form.append(entry);
  const next=button('Continue');
  // Which of Check key and Continue leads, and whether the key box shows.
  let show=()=>check.classList.add('primary');
  // The key went away elsewhere: the step is drawn as with no key.
  let forget=()=>{};
  if(preset){
    // The saved key is the step's outcome; replacing it is a separate press.
    const saved=document.createElement('p');
    saved.dataset.reviewerConfigured='';
    saved.setAttribute('role','status');
    saved.className='confirmation';
    saved.textContent=presetLines[preset];
    const replace=button('Replace key');
    replace.type='button';
    replace.className='reviewer-replace';
    const keep=button('Keep current key');
    keep.type='button';
    keep.className='reviewer-keep';
    checkRow.append(keep);
    show=replacing=>{
      entry.hidden=!replacing;
      replace.hidden=replacing;
      check.classList.toggle('primary',replacing);
      next.classList.toggle('primary',!replacing)
    };
    replace.addEventListener('click',()=>{
      show(true);
      key.focus()
    });
    keep.addEventListener('click',async()=>{
      // A check already sent decides the key; keep waits for it.
      if(check.getAttribute('aria-disabled')==='true')return;
      if(unsure&&!await sure(keep))return;
      // What was typed, and any refusal of it, go with the replacement.
      key.value='';
      key.dispatchEvent(new Event('input'));
      form.querySelector('.error')?.remove();
      show(false);
      replace.focus()
    });
    forget=()=>{
      preset=null;
      for(const node of [saved,replace,keep])node.remove();
      // Removing the key moved the settings' revision; the next check needs the new one.
      api('/api/setup/reviewer-access/labs').then(fresh=>{labs=fresh}).catch(()=>{});
      if(intro)intro.textContent=later;
      entry.hidden=false;
      next.classList.remove('primary');
      show=()=>check.classList.add('primary');
      show()
    };
    form.prepend(saved,replace);
    // Set up already, so "later" no longer applies.
    if(intro)intro.textContent=about
  }
  checkRow.append(links);
  entry.append(keyField,hint,caveat,checkRow);
  show(reopenKey);
  const actions=document.createElement('div');
  actions.className='actions';
  next.type='button';
  // A refused Continue or Skip for now leaves the step as it was, unless the
  // key went away elsewhere.
  const kept=code=>{
    if(code==='reviewer_unconfigured')forget();
    return null
  };
  next.addEventListener('click',async()=>{
    if(mutating)return;
    if(unsure&&!await sure(actions))return;
    if(!preset){
      const node=error(form,'reviewer_unchosen');
      actions.after(node);
      next.scrollIntoView?.({block:'nearest'});
      node.scrollIntoView?.({block:'nearest'});
      return
    }
    mutate('/api/setup/reviewer',{expected_revision:state.revision,outcome:'configured'},form,{submitted:next,control:kept})
  });
  const skip=button('Skip for now');
  skip.type='button';
  skip.addEventListener('click',()=>{
    if(mutating)return;
    mutate('/api/setup/reviewer',{expected_revision:state.revision,outcome:'skipped'},form,{submitted:skip,control:kept})
  });
  actions.append(next,skip);
  form.append(actions)
};
"""

__all__ = ["SETUP_REVIEWER_JS"]

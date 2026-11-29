"""The setup walkthrough's reviewer step: an OpenRouter key and model.

`setup_frontend.SETUP_JS` concatenates this source between its shared helpers
(`api`, `card`, `error`, `mutate`, `load`, `render`) and the steps after it, so
it runs in that one script's scope and defines `renderReviewer` for `render`.
"""

from __future__ import annotations

SETUP_REVIEWER_JS = r"""// The model a check on this page proved usable. A later read of reviewer access
// says only that the key is configured, so the check's own answer is kept.
let openrouterChecked=null;
const reviewerLabels={'openai/gpt-6-luna':'GPT-6 Luna','xiaomi/mimo-v2.6-flash':'MiMo 2.6 Flash','qwen/qwen3.8-flash':'Qwen 3.8 Flash','mistralai/ministral-3b-2512':'Ministral 3B','openai/gpt-5.6-luna':'GPT-5.6 Luna','mistralai/mistral-small-2603':'Mistral Small 4'};
const reviewerLabel=model=>reviewerLabels[model]||model;
const renderOpenRouterOption=(form,access,failed)=>{
  const router=document.createElement('div');
  router.className='option reviewer-option';
  const heading=document.createElement('h3');
  heading.textContent='OpenRouter';
  router.append(heading);
  const mapped=access.mapping?.engine==='openrouter'?access.mapping.model:null;
  // The recommended model is preselected; the others wait behind a toggle.
  const model=input('reviewer-model');
  model.value=mapped||access.recommendations[0]||'';
  model.placeholder='provider/model';
  model.maxLength=256;
  const cost=document.createElement('p');
  cost.setAttribute('aria-live','polite');
  const prices=document.createElement('p');
  const showCost=()=>{
    const label=reviewerLabel(model.value);
    const measured=access.cost_evidence.models.find(row=>row.model===model.value&&row.task==='cover');
    const perThousand=measured?Number(measured.per_1000_usd):0;
    // Rounded as Settings → Reviewer rounds it (ReviewerCost.tsx, #1863).
    cost.textContent=!model.value?'':measured?`${label}: ${perThousand<0.01?'under $0.01':`about $${perThousand.toFixed(2)}`} per 1,000 works.`:`${label}: cost not measured.`;
    const observed=access.cover_metadata?.model===model.value?access.cover_metadata:null;
    prices.textContent=observed?`Prices in USD: ${observed.prompt_price??'Unavailable'} per input token, ${observed.completion_price??'Unavailable'} per output token, ${observed.image_price??'Unavailable'} per image, ${observed.request_price??'Unavailable'} per request.`:'Check the key to see this model’s prices.'
  };
  model.addEventListener('input',showCost);
  showCost();
  const others=document.createElement('div');
  others.id='setup-reviewer-models';
  others.className='reviewer-models';
  others.hidden=true;
  const toggle=button('Choose another model');
  toggle.type='button';
  toggle.setAttribute('aria-expanded','false');
  toggle.setAttribute('aria-controls',others.id);
  toggle.addEventListener('click',()=>{
    const expanded=toggle.getAttribute('aria-expanded')!=='true';
    toggle.setAttribute('aria-expanded',String(expanded));
    others.hidden=!expanded
  });
  const list=document.createElement('ul');
  const seen=new Set();
  for(const candidate of [...access.recommendations.map(value=>({model:value,tier:'paid'})),...access.candidates]){
    if(seen.has(candidate.model))continue;
    seen.add(candidate.model);
    const item=document.createElement('li');
    const choose=button(`Use ${reviewerLabel(candidate.model)} (${candidate.tier==='free'?'Free':'Paid'})`);
    choose.type='button';
    choose.addEventListener('click',()=>{
      model.value=candidate.model;
      model.dispatchEvent(new Event('input'));
      model.focus()
    });
    item.append(choose);
    list.append(item)
  }
  others.append(list,field('Model ID',model));
  const key=input('reviewer-key','password');
  key.autocomplete='new-password';
  key.maxLength=2048;
  const keyField=field('OpenRouter API key',key);
  const getKey=document.createElement('p');
  getKey.className='hint';
  const getKeyLink=document.createElement('a');
  getKeyLink.href='https://openrouter.ai/settings/keys';
  getKeyLink.target='_blank';
  getKeyLink.rel='noopener noreferrer';
  getKeyLink.textContent='Get a key';
  getKey.append(getKeyLink);
  const save=button('Check key and use OpenRouter');
  save.type='button';
  save.addEventListener('click',async()=>{
    if(save.getAttribute('aria-disabled')==='true')return;
    save.setAttribute('aria-disabled','true');
    save.setAttribute('aria-live','polite');
    save.textContent='Checking key…';
    try{
      const checked=await api('/api/setup/reviewer/openrouter',{method:'POST',body:JSON.stringify({expected_revision:access.revision,api_key:key.value,model:model.value}),mutation:true});
      openrouterChecked=checked?.openrouter?.state==='usable'?checked.mapping?.model??null:null;
      key.value='';
      await render();
      // The folded card says the chosen model; Continue is next.
      const chosen=main.querySelector('[data-openrouter-selected]');
      const next=main.querySelector('.actions .primary');
      announce(chosen?.textContent||'');
      requestAnimationFrame(()=>{
        // As a refusal and its field: when both cannot fit, the result leads.
        if(chosen&&next&&next.getBoundingClientRect().bottom-chosen.getBoundingClientRect().top>innerHeight)chosen.scrollIntoView?.({block:'start'});
        else{
          chosen?.scrollIntoView?.({block:'nearest'});
          next?.scrollIntoView?.({block:'nearest'})
        }
        if(next?.isConnected)next.focus({preventScroll:true})
      })
    }catch(e){
      openrouterChecked=null;
      // What was typed stays for the next press, as in Settings.
      save.removeAttribute('aria-disabled');
      save.textContent='Check key and use OpenRouter';
      const aboutModel=['model_unavailable','model_text_only'].includes(refusal(e));
      // The refused model is shown, so its field can take focus.
      if(aboutModel){
        toggle.setAttribute('aria-expanded','true');
        others.hidden=false
      }
      // Only a refused key or model marks its field; any other refusal sits
      // under the button.
      failed(e,aboutModel?model:refusal(e)==='invalid_key'?key:null,save)
    }
  });
  // Rates and data use are reference detail, read on demand.
  const about=document.createElement('details');
  about.className='reviewer-detail';
  const aboutSummary=document.createElement('summary');
  aboutSummary.textContent='Prices and data use';
  const packet=document.createElement('p');
  packet.textContent='One request per work, with every cover it compares.';
  const freeCaveat=document.createElement('p');
  freeCaveat.textContent=access.free_tier_caveat;
  const caveat=document.createElement('p');
  caveat.textContent=access.data_use_caveat;
  about.append(aboutSummary,prices,packet,freeCaveat,caveat);
  // Once OpenRouter is chosen the card says so under its heading, and the
  // form waits behind one toggle.
  const change=document.createElement('div');
  change.id='setup-openrouter-change';
  change.append(cost,toggle,others,keyField,getKey,save);
  if(mapped){
    const selected=document.createElement('p');
    selected.dataset.openrouterSelected='';
    selected.textContent=`Selected: ${reviewerLabel(mapped)}`;
    router.append(selected);
    if(access.openrouter?.state==='usable'||openrouterChecked===mapped){
      const ready=document.createElement('p');
      ready.textContent='Status: ready to use';
      router.append(ready)
    }
    // The chosen model's cost stays in view, above the toggle.
    router.append(cost);
    const fold=button('Change model or key');
    fold.type='button';
    fold.setAttribute('aria-expanded','false');
    fold.setAttribute('aria-controls',change.id);
    change.hidden=true;
    fold.addEventListener('click',()=>{
      const expanded=fold.getAttribute('aria-expanded')!=='true';
      fold.setAttribute('aria-expanded',String(expanded));
      change.hidden=!expanded
    });
    router.append(fold)
  }
  router.append(change,about);
  form.append(router)
};
const renderReviewer=async()=>{
  const section=card('Cover reviewer (optional)','An AI model can look at cover images and tell you what it sees. It only advises, and you still choose. You can set this up later in Settings.');
  const form=document.createElement('form');
  section.append(form);
  // `control` is the field the refusal is about and `submitted` the button pressed.
  // A field refusal sits just above that button, between the field and it; a
  // button-only refusal sits directly under the button. Without either it opens the
  // form, so it is scrolled into view rather than left above a phone viewport.
  // `automatic` marks the check no one pressed.
  const failed=async(e,control,submitted,automatic=false)=>{
    // A press that got no answer may still have been saved (Settings' words).
    const code=submitted&&!automatic&&e.status===undefined?'no_answer':refusal(e);
    // Another tab rotated this form's token; read the state again before saying so.
    if(e.status===403&&e.message==='csrf'){
      const typed=[...form.querySelectorAll('input[name^="reviewer-"]')].map(field=>[field.name,field.value]);
      const label=submitted?.textContent;
      await load();
      const fresh=main.querySelector('form');
      if(!fresh)return;
      // Still on this step: the fresh button asks for the press again, with
      // what was typed kept. Otherwise the step changed, said at the top.
      const again=!automatic&&state?.next_step==='reviewer'?[...fresh.querySelectorAll('button')].find(action=>action.textContent===label):null;
      // A chosen reviewer's form starts folded; open it to the pressed button.
      const folded=again?.closest('[hidden]');
      if(folded)fresh.querySelector(`[aria-controls="${folded.id}"]`)?.click();
      if(again)for(const [name,value] of typed){
        const field=fresh.querySelector(`input[name="${name}"]`);
        if(!field||field.value===value)continue;
        field.value=value;
        field.dispatchEvent(new Event('input'));
        const others=field.closest('[hidden]');
        if(others)fresh.querySelector(`[aria-controls="${others.id}"]`)?.click()
      }
      const node=error(fresh,again?'csrf_renewed':code);
      if(again)again.after(node);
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
    if(submitted)control?submitted.before(node):submitted.after(node);
    // Bring the button in first, then its alert, so both end up on screen together.
    submitted?.scrollIntoView?.({block:'nearest'});
    node.scrollIntoView?.({block:'nearest'})
  };
  let access;
  try{access=await api('/api/setup/reviewer-access')}catch(e){
    failed(e);
    return
  }
  renderOpenRouterOption(form,access,failed);
  const actions=document.createElement('div');
  actions.className='actions';
  const next=button('Continue',true);
  next.type='button';
  next.addEventListener('click',()=>{
    if(mutating)return;
    if(!access.mapping){
      const node=error(form,'reviewer_unchosen');
      actions.after(node);
      next.scrollIntoView?.({block:'nearest'});
      node.scrollIntoView?.({block:'nearest'});
      return
    }
    mutate('/api/setup/reviewer',{expected_revision:state.revision,outcome:'configured'},form,{submitted:next})
  });
  const skip=button('Skip for now');
  skip.type='button';
  skip.addEventListener('click',()=>mutate('/api/setup/reviewer',{expected_revision:state.revision,outcome:'skipped'},form,{submitted:skip}));
  actions.append(next,skip);
  form.append(actions)
};
"""

__all__ = ["SETUP_REVIEWER_JS"]

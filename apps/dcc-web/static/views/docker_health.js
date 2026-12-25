// Mounts the conflicts view of DCC Container Updater for the selected profile.
import{api,post,can,state}from'../api.js';
import{getLanguage}from'../i18n.js';
import{notice}from'../ui.js';

function stylesheet(){
 if(document.querySelector('link[data-conflicts]'))return;
 const link=document.createElement('link');link.rel='stylesheet';link.href='/shared/conflicts.css';link.dataset.conflicts='';document.head.append(link);
}
async function follow(job,progress,profile){
 for(;;){
  const value=await api(`jobs/${job.id}?profile=${encodeURIComponent(profile)}`);
  if(value.status==='success')return value.result;
  if(value.status==='error')throw Error(value.error);
  progress(value.message||'');
  await new Promise(resolve=>setTimeout(resolve,1000));
 }
}
export async function mountDockerHealth(root,ctx){
 const profile=state.profile;  // Stay with the profile the view was opened for.
 try{
  stylesheet();
  const[{mountConflicts},texts]=await Promise.all([import('/shared/conflicts.js'),api('conflicts/texts?lang='+getLanguage())]);
  if(!ctx.valid())return;
  const language=getLanguage().toLowerCase();
  const repair=['containers.write','networks.write','compose.write'].every(can);
  await mountConflicts({root,texts,language,host:{
   permissions:{repair,configure:true},
   read:(view,id='')=>api(`conflicts/${view}${id?'/'+encodeURIComponent(id):''}?profile=${encodeURIComponent(profile)}`),
   act:async(action,payload,options)=>{
    const approval=options.confirmed?await post('confirmations',{action:'conflicts.'+action,target:options.target,profile}):{};
    const result=await post('conflicts/'+action,{...payload,profile,confirmation:approval.confirmation});
    return result.id&&result.action?follow(result,options.progress||(()=>{}),profile):result;
   },
  }}).refresh();
 }catch(error){root.innerHTML=notice(error.message,'error');}
}

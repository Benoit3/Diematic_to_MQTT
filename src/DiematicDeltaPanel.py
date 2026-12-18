#!/usr/bin/env python
# -*- coding: utf-8 -*-

import threading,queue
import logging, logging.config
from DDModbus import DDModbus
import DDModbus as DDModbusModule
import time,datetime,pytz
from enum import IntEnum
from Diematic import Diematic,DDREGISTER

#This class allows to read data from Diematic Delta regulator with the help of a RS485/TCPIP converter
#
#Write support for setpoints (temperatures, date/time):
#The Delta regulator is always bus master. Every cycle it writes a block of registers to the
#interface address (0x32) and right after reads the same block back. The interface answers the
#read with the stored block. To change a setpoint, the requested value is put into the stored
#block before the read-back. The next cycles show whether the regulator took the value over.
#Every step is logged with the prefix "Delta write".
#
#Tested on a Diematic Delta (software 9930): day, night and antifreeze temperatures of zone A
#are taken over within one cycle. Mode changes (AUTO, day, night, ...) are NOT taken over this
#way (tested: plain value, bit 0x80 kept or cleared, all mode registers 17/26/38/50 together,
#$FF flag byte, answering as remote control 0x47), so mode requests are ignored.
class DiematicDeltaPanel(Diematic):
	#number of regulator cycles (about 10 s each) to wait for a value to be taken over
	MAX_CYCLES=6

	def __init__(self,ip,port,regulatorAddress,interfaceAddress,boilerTimezone='',syncTime=False):
		super().__init__(ip,port,0,interfaceAddress,boilerTimezone,syncTime)
		#pending changes: register -> value
		self.pendingOps=dict()
		#active changes: register -> {'target':value, 'cycles':n}
		self.activeOverrides=dict()

	#move requests from the queues filled by the Diematic class into pendingOps
	def collectRequests(self):
		#generic registers (temperatures, date/time)
		while not self.regUpdateRequest.empty():
			try:
				regSet=self.regUpdateRequest.get(False)
			except queue.Empty:
				break
			for i,v in enumerate(regSet.data):
				self.pendingOps[regSet.address+i]=v
			self.logger.info('Delta write: request register '+str(regSet.address)+' <- '+str(regSet.data))

		#mode requests are not supported by the Delta on this way: drop them
		for name in ("zoneAModeUpdateRequest","zoneBModeUpdateRequest","zoneCModeUpdateRequest","hotWaterModeUpdateRequest"):
			q=getattr(self,name,None)
			while q is not None and not q.empty():
				try:
					v=q.get(False)
				except queue.Empty:
					break
				self.logger.warning('Delta write: mode change ('+name+' '+str(v)+') is not supported for Diematic Delta, ignored')

	#called for each valid block the regulator wrote to us, before it reads it back
	def handleBlock(self,frame):
		bus=self.modBusInterface
		first=frame.regAddress
		last=frame.regAddress+frame.regNb-1

		#check active overrides: taken over, or give up
		for reg in list(self.activeOverrides.keys()):
			if first<=reg<=last:
				o=self.activeOverrides[reg]
				if frame.data[reg]==o['target']:
					self.logger.info('Delta write: OK, regulator took register '+str(reg)+' = '+str(o['target']))
					del self.activeOverrides[reg]
				else:
					o['cycles']+=1
					if o['cycles']>self.MAX_CYCLES:
						self.logger.warning('Delta write: regulator did not take register '+str(reg)+' = '+str(o['target'])+' (still '+str(frame.data[reg])+'), giving up')
						del self.activeOverrides[reg]

		#new requests in this block become active overrides
		for reg in list(self.pendingOps.keys()):
			if first<=reg<=last:
				value=self.pendingOps.pop(reg)
				if value==frame.data[reg]:
					self.logger.info('Delta write: register '+str(reg)+' already '+str(value))
					self.activeOverrides.pop(reg,None)
				else:
					self.activeOverrides[reg]={'target':value,'cycles':0}
					self.logger.info('Delta write: register '+str(reg)+' '+str(frame.data[reg])+' -> '+str(value))

		#patch the stored block that will be sent back on the read request
		patch=[reg for reg in self.activeOverrides if first<=reg<=last]
		if patch and bus.lastValidSlaveFrameReceived:
			buf=bytearray(bus.lastValidSlaveFrameReceived)
			for reg in patch:
				pos=7+2*(reg-first)
				v=self.activeOverrides[reg]['target']
				buf[pos]=(v>>8)&0xFF
				buf[pos+1]=v&0xFF
			frameLength=2*frame.regNb+9
			crc=DDModbusModule.calc_crc(buf[0:frameLength-2])
			buf[frameLength-2]=crc&0xFF
			buf[frameLength-1]=(crc>>8)&0xFF
			bus.lastValidSlaveFrameReceived=bytes(buf)
			self.logger.debug('Delta write: read-back block patched for registers '+str(patch))

#modbus loop, shall run in a specific thread. Allow to exchange register values with the Dielatic regulator
	def loop(self):
		#parameter validity duration in seconds after expiration of period
		#after this timeout, interface is reset
		VALIDITY_TIME=30
		try:
			self.run=True;
			#reset timeout
			self.lastSynchroTimestamp=time.time();
			#initialize the register table with -1 - avoid crashes if registers are expected by the Diematic class but not supported dy the Delta Panel implementation
			indexes = list(range(1,737));
			self.registers = dict.fromkeys(indexes, -1);
			while self.run:
				#wait for a frame to be received
				frame=self.modBusInterface.slaveRx(self.interfaceAddress);

				#if a frame has been received
				if (frame):
					if ((frame.valid) and (frame.modbusAddress==self.interfaceAddress) and (frame.modbusFunctionCode==DDModbus.WRITE_MULTIPLE_REGISTERS)):
						self.logger.debug('A Diematic Delta valid frame has been received');
						self.logger.debug('Register data :'+ str(frame.data))

						#reset timeout
						self.lastSynchroTimestamp=time.time();

						#write support: prepare read-back answer
						try:
							self.collectRequests()
							self.handleBlock(frame)
						except Exception as exc:
							self.logger.exception(exc)

						#update the register table with the values just received
						self.registers.update(frame.data)

						#refresh regulator attribute
						self.refreshAttributes();

			self.logger.critical('Modbus Thread stopped');
		except BaseException as exc:
			self.logger.exception(exc)
